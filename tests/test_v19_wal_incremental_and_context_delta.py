from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from project_compass.agent_inbox import AgentInbox
from project_compass.dashboard import ProjectionReducer, build_dashboard_state
from project_compass.derived_context import DerivedContext, DerivedContextEdge, DerivedContextNode
from project_compass.local_plugin import WorkspaceMCPAdapter
from project_compass.mcp_server import ProjectCompassMCPServer
from project_compass.models import EvidenceEvent
from project_compass.plugin_protocol import ProjectContext, build_compact_project_context
from project_compass.project_workspace import ProjectWorkspace
from project_compass.web_server import DashboardHTTPServer


def _ts(offset_min: int = 0) -> datetime:
    return datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=offset_min)


class TestV19WalIncrementalAndContextDelta(unittest.TestCase):
    def test_wal_append_skip_rewrite_crash_tail_disable_and_cold_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            ws_root = root / ".project-memory"
            ws = ProjectWorkspace(ws_root, proj)

            base_events = [
                EvidenceEvent("ev-msg-1", "s1", "fang", "user_message", "决定：开启 WAL 增量持久化。", _ts(0), {"member_id": "fang"}),
                *[
                    EvidenceEvent(
                        f"tool-{idx}",
                        "s1",
                        "fang",
                        "tool_result" if idx % 2 else "tool_call",
                        f"trace line {idx} output payload",
                        _ts(idx + 1),
                        {"member_id": "fang"},
                    )
                    for idx in range(280)
                ],
            ]
            ws.save(base_events, complete_scan=True)
            state_mtime_before = ws.state_path.stat().st_mtime_ns
            sig_0 = ws.state_stat_signature()

            # Appending brand-new event uses WAL without rewriting state.json.
            wal_ev1 = EvidenceEvent("tool-wal-1", "s1", "fang", "tool_result", "wal appended result 1", _ts(300), {"member_id": "fang"})
            ws.save([wal_ev1])
            self.assertTrue(ws.wal_path.is_file())
            self.assertEqual(ws.state_path.stat().st_mtime_ns, state_mtime_before)
            self.assertNotEqual(ws.state_stat_signature(), sig_0)
            loaded = ws.load()
            self.assertEqual(len(loaded), len(base_events) + 1)
            self.assertEqual(loaded[-1].id, "tool-wal-1")

            # Simulate crash-truncated partial line at WAL tail -> safely ignored on load & auto-repaired on next append.
            with ws.wal_path.open("ab") as handle:
                handle.write(b'{"id":"crash-truncated')
            repaired_load = ws.load()
            self.assertEqual([ev.id for ev in repaired_load], [ev.id for ev in loaded])

            wal_ev2 = EvidenceEvent("tool-wal-2", "s1", "fang", "tool_result", "wal appended result 2", _ts(301), {"member_id": "fang"})
            ws.save([wal_ev2])
            loaded2 = ws.load()
            self.assertEqual(loaded2[-1].id, "tool-wal-2")
            self.assertEqual(len(loaded2), len(base_events) + 2)

            # Saving review state must preserve WAL events cleanly and never duplicate them into state.json.
            ws.save_review_state([], [{"fact_id": "f1", "action": "request_evidence", "observed_at": _ts(302).isoformat(), "reviewer": "fang"}], [])
            full_events, _, hist, _ = ws.load_full_state()
            self.assertEqual(len(full_events), len(base_events) + 2)
            self.assertEqual(len(hist), 1)
            raw_state_events = json.loads(ws.state_path.read_text(encoding="utf-8"))["events"]
            self.assertEqual(len(raw_state_events), len(base_events))

            # Compact old pure tools into cold seek-indexed tier and verify O(1) lookup.
            stats = ws.compact_cold_tools(keep_recent_tools=40)
            self.assertEqual(stats["cold_count"], 242)
            self.assertTrue(ws.cold_tools_path.is_file())
            self.assertTrue(ws.cold_offsets_path.is_file())
            self.assertFalse(ws.wal_path.exists())
            cold_hit = ws.load_event_by_id("tool-3")
            self.assertIsNotNone(cold_hit)
            self.assertEqual(cold_hit.id, "tool-3")
            self.assertIn("trace line 3", cold_hit.content)
            self.assertEqual(len(ws.load()), len(base_events) + 2)

            # Rollback checkpoint folds cold tier back into self-contained state.json.
            ws.checkpoint_to_state_json()
            self.assertFalse(ws.cold_tools_path.exists())
            self.assertFalse(ws.cold_offsets_path.exists())
            self.assertFalse(ws.wal_path.exists())
            self.assertEqual(len(ws.load()), len(base_events) + 2)

            # COMPASS_DISABLE_WAL=1 bypasses WAL completely.
            with patch.dict(os.environ, {"COMPASS_DISABLE_WAL": "1"}):
                wal_ev3 = EvidenceEvent("tool-nowal-3", "s1", "fang", "tool_result", "direct write", _ts(303), {"member_id": "fang"})
                ws.save([wal_ev3])
                self.assertFalse(ws.wal_path.exists())
                self.assertEqual(ws.load()[-1].id, "tool-nowal-3")

    def test_o1_query_state_direct_evidence_lookup_skips_full_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            ws_root = root / ".project-memory"
            ws = ProjectWorkspace(ws_root, proj)
            events = [
                EvidenceEvent("ev-goal", "s1", "fang", "user_message", "目标：优化冷证据展开。", _ts(0), {"member_id": "fang"}),
                *[
                    EvidenceEvent(f"ev-t{i}", "s1", "fang", "tool_result", f"cold raw detail #{i}", _ts(i + 1), {"member_id": "fang"})
                    for i in range(60)
                ],
            ]
            ws.save(events, complete_scan=True)
            ws.compact_cold_tools(keep_recent_tools=10)
            ctx = ProjectContext.for_project(proj, "fang", "s1", "codex")
            adapter = WorkspaceMCPAdapter(ws, ctx)

            with patch("project_compass.local_plugin.build_dashboard_state", side_effect=AssertionError("must not rebuild full dashboard")):
                resp = adapter.dispatch("state.query", {"question": "ev-t4", "project_id": adapter.context.project_id})

            self.assertEqual(resp["investigation_stats"].get("fast_path"), "o1_direct_lookup")
            self.assertIn("cold raw detail #4", resp["answer"]["findings"][0]["quote"])
            self.assertEqual(resp["evidence"][0]["id"], "ev-t4")

    def test_projection_reducer_parity_with_dense_window_and_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            src_msg = "We agreed on WAL incremental persistence."
            q_storage = "WAL incremental persistence"
            s_storage = src_msg.index(q_storage)
            base_events = [
                EvidenceEvent(
                    "ev-dec-1",
                    "s1",
                    "fang",
                    "fact_proposal",
                    q_storage,
                    _ts(0),
                    {
                        "member_id": "fang",
                        "facts": [
                            {
                                "kind": "decision",
                                "subject_key": "decision:storage",
                                "value": q_storage,
                                "quote": q_storage,
                                "source_id": "ev-src-1",
                                "source_start": s_storage,
                                "source_end": s_storage + len(q_storage),
                                "claim_type": "user_statement",
                            }
                        ],
                    },
                ),
                EvidenceEvent("ev-src-1", "s1", "fang", "user_message", src_msg, _ts(0), {"member_id": "fang"}),
                *[
                    EvidenceEvent(f"ev-tool-{i}", "s1", "fang", "tool_result", f"dense tool payload {i}", _ts(i + 1), {"member_id": "fang"})
                    for i in range(415)
                ],
            ]
            reducer = ProjectionReducer()
            s0 = reducer.compute(base_events, project_path=str(proj))
            self.assertEqual(reducer._last_mode, "full")

            # Exact hit when nothing changes.
            _ = reducer.compute(base_events, project_path=str(proj))
            self.assertEqual(reducer._last_mode, "hit")

            delta_text_1 = "verified WAL incremental persistence; Run benchmark"
            q_bench = "Run benchmark"
            s_bench = delta_text_1.index(q_bench)
            extra_tools = [
                EvidenceEvent("ev-tool-new-1", "s1", "fang", "tool_result", delta_text_1, _ts(500), {"member_id": "fang"}),
                EvidenceEvent("ev-tool-new-2", "s1", "fang", "tool_call", "checking metrics", _ts(501), {"member_id": "fang"}),
            ]
            extended = [*base_events, *extra_tools]
            s_inc = reducer.compute(extended, project_path=str(proj))
            self.assertEqual(reducer._last_mode, "delta")
            s_full = build_dashboard_state(extended, project_path=str(proj))
            self.assertEqual(ProjectionReducer.verify_parity(s_inc, s_full), [])

            # Appending a fact proposal forces full recompute and preserves exact parity.
            prop_ev = EvidenceEvent(
                "ev-prop-2",
                "s1",
                "fang",
                "fact_proposal",
                "task follow-up",
                _ts(502),
                {
                    "member_id": "fang",
                    "facts": [
                        {
                            "kind": "task",
                            "subject_key": "task:bench",
                            "value": "Run benchmark",
                            "quote": q_bench,
                            "source_id": "ev-tool-new-1",
                            "source_start": s_bench,
                            "source_end": s_bench + len(q_bench),
                            "claim_type": "assistant_report",
                            "task_state": "pending",
                        }
                    ],
                },
            )
            extended2 = [*extended, prop_ev]
            s_after_prop = reducer.compute(extended2, project_path=str(proj))
            self.assertEqual(reducer._last_mode, "full")
            self.assertEqual(ProjectionReducer.verify_parity(s_after_prop, build_dashboard_state(extended2, project_path=str(proj))), [])

    def test_state_revision_incremental_prefix_hash_tracks_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            ev1 = EvidenceEvent("ev-1", "s1", "fang", "user_message", "hello", _ts(0), {"member_id": "fang"})
            ev2 = EvidenceEvent("ev-2", "s1", "fang", "tool_result", "world", _ts(1), {"member_id": "fang"})
            srv = DashboardHTTPServer(("127.0.0.1", 0), [ev1], project_path=str(proj), sample_mode=False)
            try:
                rev1 = srv.state_revision()
                self.assertEqual(srv.state_revision(), rev1)
                srv.dashboard_events.append(ev2)
                rev2 = srv.state_revision()
                self.assertNotEqual(rev2, rev1)
                srv._reset_state_caches(bump_version=False, clear_event_dicts=True)
                self.assertEqual(srv.state_revision(), rev2)
            finally:
                srv.server_close()

    def test_project_context_prefix_etag_delta_and_focus_files_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            (proj / "src").mkdir(parents=True)
            (proj / "src" / "app.py").write_text("def handle_login():\n    return True\n", encoding="utf-8")
            ws_root = root / ".project-memory"
            ws = ProjectWorkspace(ws_root, proj)
            src_app = "We must keep token check in handle_login."
            q_app = "keep token check"
            s_app = src_app.index(q_app)
            ev1 = EvidenceEvent("ev-1", "s1", "fang", "user_message", src_app, _ts(0), {"member_id": "fang", "source_ref": "src/app.py"})
            prop = EvidenceEvent(
                "prop-1",
                "s1",
                "fang",
                "fact_proposal",
                q_app,
                _ts(1),
                {
                    "member_id": "fang",
                    "facts": [
                        {
                            "kind": "decision",
                            "subject_key": "decision:auth",
                            "value": q_app,
                            "quote": q_app,
                            "source_id": "ev-1",
                            "source_start": s_app,
                            "source_end": s_app + len(q_app),
                            "claim_type": "user_statement",
                        }
                    ],
                },
            )
            ws.save([ev1, prop], complete_scan=True)

            dctx = DerivedContext(
                ws.project_id,
                "src",
                "sha256:test",
                _ts(0),
                (
                    DerivedContextNode("n-fn", "function", "handle_login", "src/app.py"),
                    DerivedContextNode("n-caller", "function", "dispatch_request", "src/router.py"),
                ),
                (
                    DerivedContextEdge("e-1", "n-caller", "n-fn", "calls"),
                ),
            )
            state = build_dashboard_state([ev1, prop], project_path=str(proj), derived_context=dctx)
            ctx = ProjectContext.for_project(proj, "fang", "s1", "codex")

            full = build_compact_project_context(ctx, state, [ev1, prop], focus_files=["src/app.py"], derived_context=dctx)
            self.assertTrue(str(full.get("prefix_etag", "")).startswith("ctx-"))
            self.assertIn("surgical_context", full)
            card_bytes = len(json.dumps(full["surgical_context"], ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(card_bytes, 2500)
            self.assertEqual(full["surgical_context"]["contract_risks"][0]["symbol"], "handle_login")

            delta_resp = build_compact_project_context(
                ctx,
                state,
                [ev1, prop],
                since_etag=full["prefix_etag"],
                focus_files=["src/app.py"],
                derived_context=dctx,
            )
            self.assertTrue(delta_resp.get("unchanged_prefix"))
            self.assertEqual(delta_resp["prefix_etag"], full["prefix_etag"])
            self.assertIn("delta", delta_resp)
            self.assertNotIn("accepted_facts", delta_resp)

            # Changing confirmed prefix invalidates prefix_etag and forces full context return.
            state_accepted = build_dashboard_state(
                [ev1, prop],
                project_path=str(proj),
                fact_reviews=[{"fact_id": "fact-prop-1", "action": "accept_fact", "subject_key": "decision:auth", "reviewer": "fang", "observed_at": _ts(2).isoformat()}],
            )
            # Also ensure mismatched etag falls back cleanly to full payload.
            refreshed = build_compact_project_context(ctx, state_accepted, [ev1, prop], since_etag="ctx-stale-etag-0000")
            self.assertFalse(refreshed.get("unchanged_prefix", False))
            self.assertIn("accepted_facts", refreshed)

            # Check MCP end-to-end tool dispatch preserves default cache isolation when custom args are passed.
            server = ProjectCompassMCPServer(WorkspaceMCPAdapter(ws, ctx))
            res1 = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "project_context", "arguments": {}}})
            etag = res1["result"]["structuredContent"]["prefix_etag"]
            res2 = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "project_context", "arguments": {"since_etag": etag}}})
            self.assertTrue(res2["result"]["structuredContent"]["unchanged_prefix"])
            res3 = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "project_context", "arguments": {}}})
            self.assertIn("core_goal", res3["result"]["structuredContent"])
            self.assertNotIn("unchanged_prefix", res3["result"]["structuredContent"])

    def test_propose_fact_enforces_streaming_quote_validator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            ws = ProjectWorkspace(root / ".project-memory", proj)
            src = EvidenceEvent("ev-src", "s1", "fang", "user_message", "We selected atomic WAL append mode.", _ts(0), {"member_id": "fang"})
            ws.save([src], complete_scan=True)
            events = ws.load()
            inbox = AgentInbox(
                {
                    "schema_version": 1,
                    "project_path": str(proj),
                    "owner_id": "fang",
                    "clients": [{"client_id": "c1", "member_id": "agent-c1", "session_id": "s1", "agent": "codex", "token": "t" * 40}],
                },
                ws,
                events,
            )
            client = inbox.clients[0]
            with self.assertRaises(ValueError):
                inbox.propose(
                    client,
                    {
                        "schema_version": 1,
                        "proposals": [
                            {
                                "id": "p-bad",
                                "source_id": "ev-src",
                                "kind": "decision",
                                "subject_key": "storage",
                                "quote": "We selected WAL mode.",  # non-contiguous skipped word
                            }
                        ],
                    },
                )
            ok = inbox.propose(
                client,
                {
                    "schema_version": 1,
                    "proposals": [
                        {
                            "id": "p-good",
                            "source_id": "ev-src",
                            "kind": "decision",
                            "subject_key": "storage",
                            "quote": "atomic WAL append mode",
                        }
                    ],
                },
            )
            self.assertEqual(ok["appended"], 1)


if __name__ == "__main__":
    unittest.main()
