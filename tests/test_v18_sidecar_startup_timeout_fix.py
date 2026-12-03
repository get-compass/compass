"""Regression tests for v1.8 Sidecar startup timeout fix (single-pass load, cursor, tail trim, deferred handshake)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from project_compass.activity_stream import build_session_activity_stream
from project_compass.dashboard import build_dashboard_state
import project_compass.derived_context as derived_ctx_mod
from project_compass.local_plugin import cold_start_bootstrap_workspace
from project_compass.models import EvidenceEvent, EvidenceRelation, EvidenceRelationMethod, EvidenceRelationStatus
from project_compass.onboarding import build_and_save_workspace_code_index, load_workspace_derived_context
from project_compass.project_workspace import ProjectWorkspace
from project_compass.sidecar_backend import build_sidecar_server
from project_compass.transcript_watcher import AutoTranscriptIntake, TranscriptWatcher
from project_compass.evidence_linking import _preview
from project_compass.plugin_protocol import ProjectContext, build_compact_project_context
from project_compass.web_server import (
    _DASHBOARD_CACHE_FILENAME,
    _code_index_stat_signature,
    _compact_http_dashboard_state,
    _write_dashboard_state_cache,
    create_dashboard_server,
    load_dashboard_state_cache,
    load_dashboard_state_cache_from_paths,
    save_dashboard_state_cache_async,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_transcript_line(step: int, text: str) -> str:
    return json.dumps(
        {
            "step_index": step,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-12-01T10:00:00Z",
            "content": f"<USER_REQUEST>{text}</USER_REQUEST>",
        },
        ensure_ascii=False,
    )


class SidecarStartupTimeoutFixTests(unittest.TestCase):
    def test_load_full_state_consistency_and_single_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            ws = ProjectWorkspace(root / ".project-memory", proj)
            with self.assertRaises(FileNotFoundError):
                ws.load_full_state()

            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ev1 = EvidenceEvent("ev-1", "s1", "fang", "user_message", "决定采用纯本地路线", t0, {"member_id": "fang"})
            ev2 = EvidenceEvent("ev-2", "s1", "fang", "test_result", "单测全绿", t0, {"exit_code": 0})
            ws.save([ev1, ev2], complete_scan=True)

            rel = EvidenceRelation(
                "rel-1",
                "fact-1",
                "ev-2",
                "supports",
                EvidenceRelationStatus.CONFIRMED,
                EvidenceRelationMethod.HUMAN,
                1.0,
                "explicit test confirmation",
                "fang",
            )
            history = [{"action": "accept_fact", "fact_id": "fact-1", "reviewer": "fang"}]
            fact_reviews = [{"action": "accept_fact", "fact_id": "fact-1", "subject_key": "dec.1", "reviewer": "fang"}]
            ws.save_review_state([rel], history, fact_reviews)

            expected_events = ws.load()
            expected_rel, expected_hist, expected_fr = ws.load_review_state()

            read_calls = 0
            orig_read_state = ws._read_state

            def counted_read_state():
                nonlocal read_calls
                read_calls += 1
                return orig_read_state()

            with patch.object(ws, "_read_state", side_effect=counted_read_state):
                events, confirmed, rev_hist, f_reviews = ws.load_full_state()

            self.assertEqual(read_calls, 1)
            self.assertEqual([e.id for e in events], [e.id for e in expected_events])
            self.assertEqual([r.id for r in confirmed], [r.id for r in expected_rel])
            self.assertEqual(rev_hist, expected_hist)
            self.assertEqual(f_reviews, expected_fr)

    def test_cold_start_bootstrap_workspace_loads_once_when_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            (proj / "README.md").write_text("# Demo\n", encoding="utf-8")
            ws = ProjectWorkspace(root / ".project-memory", proj)
            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ws.save([EvidenceEvent("ev-1", "s1", "fang", "user_message", "已有记录", t0)], complete_scan=True)

            load_calls = 0
            orig_load = ws.load

            def counted_load():
                nonlocal load_calls
                load_calls += 1
                return orig_load()

            with patch.object(ws, "load", side_effect=counted_load):
                events, created = cold_start_bootstrap_workspace(ws)

            self.assertEqual(load_calls, 1)
            self.assertFalse(created)
            self.assertEqual([e.id for e in events], ["ev-1"])

    def test_transcript_watcher_cursor_persistence_corruption_and_truncation_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tx = root / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            tx.parent.mkdir(parents=True)
            cursor_file = root / ".project-memory" / "transcript-cursors.json"

            line1 = _make_transcript_line(1, "第一条用户决策：采用确定性索引")
            line2 = _make_transcript_line(2, "第二条用户决策：保持零依赖")
            tx.write_text(line1 + "\n" + line2 + "\n", encoding="utf-8")

            w1 = TranscriptWatcher(tx, member_id="fang", cursor_path=cursor_file)
            evs1: list[EvidenceEvent] = []
            st1 = w1.sync(events=evs1)
            self.assertTrue(st1["updated"])
            self.assertEqual(len(evs1), 2)
            self.assertTrue(cursor_file.is_file())
            saved_cursor = json.loads(cursor_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_cursor[str(tx.resolve())]["offset"], tx.stat().st_size)
            self.assertEqual(saved_cursor[str(tx.resolve())]["line_count"], 2)

            # New watcher resumes from persisted offset and only ingests appended line3
            line3 = _make_transcript_line(3, "第三条用户决策：游标续读不重复")
            with tx.open("a", encoding="utf-8") as handle:
                handle.write(line3 + "\n")

            w2 = TranscriptWatcher(tx, member_id="fang", cursor_path=cursor_file, initial_events=evs1)
            self.assertEqual(w2.last_byte_offset, saved_cursor[str(tx.resolve())]["offset"])
            evs2 = list(evs1)
            st2 = w2.sync(events=evs2)
            self.assertTrue(st2["updated"])
            self.assertEqual(st2["new_events_count"], 1)
            self.assertEqual(len(evs2), 3)

            # Truncation while running resets offset cleanly to 0
            line_rot = _make_transcript_line(1, "日志轮转后的首条记录")
            tx.write_text(line_rot + "\n", encoding="utf-8")
            self.assertLess(tx.stat().st_size, w2.last_byte_offset)
            evs_rot: list[EvidenceEvent] = []
            st_rot = w2.sync(events=evs_rot)
            self.assertTrue(st_rot["updated"])
            self.assertEqual(len(evs_rot), 1)
            self.assertEqual(w2.last_byte_offset, tx.stat().st_size)

            # Saved offset > file_size on init falls back safely to 0; corrupted cursor JSON doesn't crash
            cursor_file.write_text(
                json.dumps({str(tx.resolve()): {"offset": tx.stat().st_size + 4096, "line_count": 99}}),
                encoding="utf-8",
            )
            w_oversized = TranscriptWatcher(tx, member_id="fang", cursor_path=cursor_file)
            self.assertEqual(w_oversized.last_byte_offset, 0)

            cursor_file.write_text("{broken-json", encoding="utf-8")
            w_corrupt = TranscriptWatcher(tx, member_id="fang", cursor_path=cursor_file)
            self.assertEqual(w_corrupt.last_byte_offset, 0)
            st_corrupt = w_corrupt.sync(events=[])
            self.assertTrue(st_corrupt["updated"])

    def test_large_transcript_over_4mb_tail_trim_fast_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tx = root / "conv-large" / ".system_generated" / "logs" / "transcript.jsonl"
            tx.parent.mkdir(parents=True)
            cursor_file = root / ".project-memory" / "transcript-cursors.json"

            # Build >4.4 MB JSONL with an identifiable early record and tail record
            pad = "padding_token " * 120
            early_line = _make_transcript_line(1, f"EARLY_HEAD_MARKER {pad}")
            mid_line = json.dumps({"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": pad})
            tail_line = _make_transcript_line(9999, "TAIL_LATEST_DECISION：只切入尾部最新日志")
            chunk_lines = [early_line] + [mid_line] * 2500 + [tail_line]
            tx.write_text("\n".join(chunk_lines) + "\n", encoding="utf-8")
            self.assertGreater(tx.stat().st_size, 4 * 1024 * 1024)

            t_start = time.perf_counter()
            watcher = TranscriptWatcher(
                tx,
                member_id="fang",
                max_initial_read_bytes=2 * 1024 * 1024,
                cursor_path=cursor_file,
            )
            events: list[EvidenceEvent] = []
            status = watcher.sync(events=events)
            elapsed = time.perf_counter() - t_start

            self.assertLess(elapsed, 1.0, f"Tail-trimmed sync took too long: {elapsed:.3f}s")
            self.assertTrue(status.get("tail_trimmed"))
            self.assertGreater(status.get("skipped_prefix_bytes", 0), 0)
            self.assertEqual(status.get("offset"), tx.stat().st_size)
            self.assertTrue(any("TAIL_LATEST_DECISION" in ev.content for ev in events))
            self.assertFalse(any("EARLY_HEAD_MARKER" in ev.content for ev in events))

    def test_sidecar_child_large_transcript_handshake_under_3s_and_clean_eof_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "large_proj"
            proj.mkdir()
            (proj / "README.md").write_text("# Large Log Project\n核心目标：冷启动 3 秒内握手。", encoding="utf-8")
            ws = ProjectWorkspace(proj / ".project-memory", proj)
            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ws.save([EvidenceEvent("ev-base-1", "s1", "fang", "user_message", "基线事实", t0)], complete_scan=True)

            brain = root / "brain"
            tx = brain / "conv-huge-1" / ".system_generated" / "logs" / "transcript.jsonl"
            tx.parent.mkdir(parents=True)
            pad = "noise_word " * 140
            lines = [_make_transcript_line(1, f"Workspace: {proj}\n初始化任务")]
            lines.extend(
                json.dumps({"step_index": i + 2, "source": "MODEL", "type": "GENERIC", "content": pad})
                for i in range(2600)
            )
            lines.append(_make_transcript_line(2605, f"Workspace: {proj}\nTAIL_SYNC_READY"))
            tx.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertGreater(tx.stat().st_size, 4 * 1024 * 1024)

            env = dict(os.environ)
            src_root = str(REPO_ROOT / "src")
            env["PYTHONPATH"] = os.pathsep.join([src_root, env.get("PYTHONPATH", "")]) if env.get("PYTHONPATH") else src_root
            env["COMPASS_ANTIGRAVITY_BRAIN_DIR"] = str(brain)
            env["SAMPLE_MODE"] = "false"

            t_spawn = time.perf_counter()
            proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "project_compass.sidecar_backend", "--sidecar-child", "--project-path", str(proj)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
                encoding="utf-8",
            )
            try:
                line = proc.stdout.readline().strip()
                handshake_elapsed = time.perf_counter() - t_spawn
                if not line:
                    err_text = proc.stderr.read() if proc.stderr is not None else ""
                    self.fail(f"Missing handshake output; stderr={err_text}")
                info = json.loads(line)
                self.assertGreater(int(info["port"]), 0)
                self.assertLess(handshake_elapsed, 3.0, f"Handshake exceeded 3.0s: {handshake_elapsed:.3f}s")

                with urlopen(f"http://127.0.0.1:{info['port']}/api/health", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

                proc.stdin.close()
                rc = proc.wait(timeout=5)
                self.assertEqual(rc, 0)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None and not stream.closed:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)

    def test_deferred_intake_project_switch_guard_and_shell_503_surface(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_a = root / "proj_a"
            proj_b = root / "proj_b"
            proj_a.mkdir()
            proj_b.mkdir()
            (proj_a / "README.md").write_text("# A\n", encoding="utf-8")
            (proj_b / "README.md").write_text("# B\n", encoding="utf-8")

            brain = root / "brain"
            tx_a = brain / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl"
            tx_a.parent.mkdir(parents=True)
            tx_a.write_text(_make_transcript_line(1, f"Workspace: {proj_a}\nA_ONLY_FACT") + "\n", encoding="utf-8")

            gate = threading.Event()
            with patch.dict(os.environ, {"COMPASS_ANTIGRAVITY_BRAIN_DIR": str(brain), "SAMPLE_MODE": "false"}):
                srv = build_sidecar_server(proj_a, port=0, workspace_root=proj_a / ".project-memory", defer_intake=True)
                try:
                    auto_intake = getattr(srv, "_initial_auto_intake", None)
                    self.assertIsInstance(auto_intake, AutoTranscriptIntake)
                    self.assertTrue(srv.intake_status.get("syncing"))
                    orig_pre = auto_intake.pre_discover

                    def slow_pre_discover(*, force: bool = False):
                        gate.wait(timeout=2.0)
                        return orig_pre(force=force)

                    with patch.object(auto_intake, "pre_discover", side_effect=slow_pre_discover):
                        srv.start_deferred_intake_sync(auto_intake, srv.dashboard_project_path)
                        # Simulate user switching active project before background discovery finishes
                        srv.activate_project_workspace(str(proj_b))
                        gate.set()
                        time.sleep(0.15)
                        self.assertEqual(Path(srv.dashboard_project_path).resolve(), proj_b.resolve())
                        self.assertFalse(any("A_ONLY_FACT" in ev.content for ev in srv.dashboard_events))
                finally:
                    gate.set()
                    srv.server_close()

        main_mjs = (
            REPO_ROOT / "src" / "project_compass" / "antigravity_plugin" / "compass" / "sidecars" / "compass_board" / "main.mjs"
        ).read_text(encoding="utf-8")
        self.assertIn("}, 25000);", main_mjs)
        self.assertIn("timeout: 25000", main_mjs)
        self.assertIn("重试启动", main_mjs)
        self.assertIsNone(re.search(r"\b(?:alert|confirm|prompt)\s*\(", main_mjs))

        app_js = (REPO_ROOT / "src" / "project_compass" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("controller.abort()", app_js)
        self.assertIn('controller.abort(new Error("请求超时"))', app_js)
        self.assertIn("timeoutMs: 20000", app_js)

    def test_dashboard_cache_hit_lazy_hydration_and_state_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            (proj / "README.md").write_text("# Cached App\n目标：秒开体验。\n", encoding="utf-8")
            ws_root = root / ".project-memory"
            ws = ProjectWorkspace(ws_root, proj)
            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ev1 = EvidenceEvent("ev-c1", "s1", "fang", "user_message", "决定使用增量快照缓存。", t0, {"member_id": "fang"})
            ws.save([ev1], complete_scan=True)

            full_state = build_dashboard_state([ev1], project_path=str(proj))
            save_dashboard_state_cache_async(ws, ws.state_stat_signature(), _code_index_stat_signature(ws), full_state)
            deadline = time.perf_counter() + 2.0
            cached = None
            while time.perf_counter() < deadline:
                cached = load_dashboard_state_cache(ws)
                if cached is not None:
                    break
                time.sleep(0.02)
            self.assertIsNotNone(cached)

            with patch.dict(
                os.environ,
                {"SAMPLE_MODE": "false", "COMPASS_ANTIGRAVITY_BRAIN_DIR": str(root / "empty-brain")},
            ):
                srv = build_sidecar_server(proj, port=0, workspace_root=ws_root, defer_intake=True)
                try:
                    self.assertFalse(srv._hydration_ready.is_set())
                    self.assertIsNotNone(srv._latest_state_snapshot)
                    port = int(srv.server_address[1])
                    t_serve = threading.Thread(target=srv.serve_forever, daemon=True)
                    t_serve.start()
                    with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as resp:
                        self.assertEqual(resp.status, 200)
                        wire_payload = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(wire_payload["project"]["evidence_count"], full_state["project"]["evidence_count"])

                    srv.start_deferred_hydration_and_intake(ws_root, str(proj.resolve()))
                    srv.ensure_hydrated(timeout=5.0)
                    self.assertTrue(srv._hydration_ready.is_set())
                    self.assertTrue(any(e.id == "ev-c1" for e in srv.dashboard_events))
                finally:
                    srv.shutdown()
                    srv.server_close()

            # Mutating state.json must immediately invalidate dashboard-state-cache.json
            ev2 = EvidenceEvent("ev-c2", "s1", "fang", "user_message", "新事件使旧缓存失效。", t0)
            ws.save([ev2])
            self.assertIsNone(load_dashboard_state_cache(ws))

    def test_compact_http_dashboard_state_preserves_counts_and_citations_while_trimming_tools(self) -> None:
        evidence = [
            {"id": f"ev-tool-{i}", "kind": "tool_result", "content_preview": f"tool {i}"}
            for i in range(850)
        ]
        evidence.insert(0, {"id": "ev-fact-cited", "kind": "user_message", "content_preview": "core decision"})
        evidence.insert(1, {"id": "ev-rel-cited", "kind": "tool_result", "content_preview": "rel evidence"})
        payload = {
            "project": {"name": "demo", "evidence_count": len(evidence), "fact_count": 1},
            "team": {"facts": [{"id": "f-1", "evidence_ids": ["ev-fact-cited"]}], "evidence_ids": ["ev-fact-cited", "ev-tool-1"]},
            "personal": {"fang": {"facts": [], "evidence_ids": ["ev-fact-cited", "ev-tool-1"]}},
            "candidate_relations": [{"id": "r-1", "fact_id": "f-1", "evidence_id": "ev-rel-cited"}],
            "confirmed_relations": [],
            "evidence_requests": [],
            "activity_stream": [{"id": "ev-tool-10", "evidence_ids": ["ev-tool-10"]}],
            "personal_activity": [],
            "evidence": evidence,
        }
        compact = _compact_http_dashboard_state(payload)
        self.assertTrue(compact.get("evidence_catalog_trimmed"))
        self.assertEqual(compact["evidence_catalog_total"], 852)
        self.assertEqual(compact["project"]["evidence_count"], 852)
        kept_ids = {item["id"] for item in compact["evidence"]}
        self.assertIn("ev-fact-cited", kept_ids)
        self.assertIn("ev-rel-cited", kept_ids)
        self.assertIn("ev-tool-10", kept_ids)
        self.assertIn("ev-tool-849", kept_ids)
        self.assertNotIn("ev-tool-1", kept_ids)
        self.assertEqual(compact["team"]["evidence_ids"], ["ev-fact-cited"])
        self.assertEqual(compact["personal"]["fang"]["evidence_ids"], ["ev-fact-cited"])
        self.assertLess(len(compact["evidence"]), 200)

    def test_derived_context_disk_freshness_cache_hit_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "pyproj"
            (proj / "src").mkdir(parents=True)
            mod_file = proj / "src" / "app.py"
            mod_file.write_text("def hello():\n    return 1\n", encoding="utf-8")
            ws = ProjectWorkspace(root / ".project-memory", proj)
            build_and_save_workspace_code_index(ws)
            dc = load_workspace_derived_context(ws)
            self.assertIsNotNone(dc)
            self.assertTrue(dc.source_current(proj))

            with derived_ctx_mod._DIR_CURRENT_LOCK:
                derived_ctx_mod._DIR_CURRENT_CACHE.clear()
            dc_reloaded = load_workspace_derived_context(ws)
            self.assertIsNotNone(dc_reloaded)
            with patch("project_compass.derived_context.fingerprint_source", side_effect=AssertionError("should use disk cache")):
                self.assertTrue(dc_reloaded.source_current(proj))

            # Modifying source invalidates the freshness cache immediately
            time.sleep(0.02)
            mod_file.write_text("def hello():\n    return 222\n", encoding="utf-8")
            self.assertFalse(dc_reloaded.source_current(proj))

    def test_activity_stream_windowed_matches_full_for_newest_limit(self) -> None:
        from datetime import timedelta

        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        events: list[EvidenceEvent] = []
        for i in range(900):
            ts = t0 + timedelta(seconds=i)
            if i % 25 == 0:
                events.append(EvidenceEvent(f"u-{i}", "s1", "fang", "user_message", f"step {i}", ts, {"member_id": "fang"}))
            else:
                events.append(
                    EvidenceEvent(
                        f"t-{i}",
                        "s1",
                        "antigravity",
                        "tool_result",
                        f"Read file_{i}.py",
                        ts,
                        {"member_id": "fang", "tool": "read_file", "exit_code": 0},
                    )
                )
        windowed = build_session_activity_stream(events, limit=15)
        full = build_session_activity_stream(events, limit=900)[:15]
        self.assertEqual(windowed, full)

    def test_ndjson_cache_zero_copy_startup_out_of_order_seq_and_toctou_guard(self) -> None:
        from urllib.request import Request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            (proj / "README.md").write_text("# Zero Copy\n", encoding="utf-8")
            ws_root = root / ".project-memory"
            ws = ProjectWorkspace(ws_root, proj)
            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ev1 = EvidenceEvent("ev-z1", "s1", "fang", "user_message", "零拷贝测试", t0, {"member_id": "fang"})
            ws.save([ev1], complete_scan=True)

            full_state = build_dashboard_state([ev1], project_path=str(proj))
            full_state["intake"] = {
                "enabled": True,
                "channel": "antigravity",
                "thread_id": "stale-thread-id",
                "member_id": "stale-member",
                "error": "stale error",
                "paused_reason": "stale pause",
                "refreshable": True,
            }
            full_state["state_version"] = 42
            full_state["project_scan"] = {"enabled": True, "last_checked_at": "2026-12-01T09:00:00+00:00"}

            save_dashboard_state_cache_async(ws, ws.state_stat_signature(), _code_index_stat_signature(ws), full_state)
            cache_path = ws.state_path.parent / _DASHBOARD_CACHE_FILENAME
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline and not cache_path.is_file():
                time.sleep(0.02)
            self.assertTrue(cache_path.is_file())

            raw_lines = cache_path.read_bytes().splitlines()
            self.assertEqual(len(raw_lines), 2)
            self.assertLess(len(raw_lines[0]), 300)
            line2_obj = json.loads(raw_lines[1].decode("utf-8"))
            self.assertEqual(line2_obj["state_version"], 0)
            self.assertNotIn("thread_id", line2_obj["intake"])
            self.assertNotIn("error", line2_obj["intake"])
            self.assertNotIn("paused_reason", line2_obj["intake"])
            self.assertFalse(line2_obj["intake"]["refreshable"])

            # Cold load_dashboard_state_cache_from_paths returns raw bytes and parses only <300B line 1
            loads_sizes: list[int] = []
            orig_loads = json.loads

            def tracked_loads(s, *args, **kwargs):
                loads_sizes.append(len(s))
                return orig_loads(s, *args, **kwargs)

            with patch("project_compass.web_server.json.loads", side_effect=tracked_loads):
                raw_payload_bytes = load_dashboard_state_cache_from_paths(ws_root, proj)
            self.assertIsInstance(raw_payload_bytes, bytes)
            self.assertEqual(len(loads_sizes), 1)
            self.assertLess(loads_sizes[0], 300)

            # Serving first GET /api/state must do zero json.loads and zero json.dumps
            with patch.dict(os.environ, {"SAMPLE_MODE": "false", "COMPASS_ANTIGRAVITY_BRAIN_DIR": str(root / "empty-brain")}):
                srv = build_sidecar_server(proj, port=0, workspace_root=ws_root, defer_intake=True)
                try:
                    self.assertIsNone(srv._latest_state_snapshot_cache)
                    self.assertIsNotNone(srv._initial_cached_state_bytes)
                    port = int(srv.server_address[1])
                    t_serve = threading.Thread(target=srv.serve_forever, daemon=True)
                    t_serve.start()
                    with (
                        patch("project_compass.web_server.json.loads", side_effect=AssertionError("no json.loads on cold first GET")),
                        patch("project_compass.web_server.json.dumps", side_effect=AssertionError("no json.dumps on cold first GET")),
                    ):
                        with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as resp:
                            self.assertEqual(resp.status, 200)
                            served_raw = resp.read()
                    self.assertEqual(served_raw, raw_payload_bytes)
                finally:
                    srv.shutdown()
                    srv.server_close()

            # Out-of-order async write sequence protection and failure non-sticky sig
            current_seq = 2
            sig = ws.state_stat_signature()
            csig = _code_index_stat_signature(ws)
            stale_bytes = json.dumps({"marker": "stale", "evidence": []}).encode("utf-8")
            fresh_bytes = json.dumps({"marker": "fresh", "evidence": []}).encode("utf-8")
            self.assertTrue(_write_dashboard_state_cache(cache_path, ws.project_id, sig, csig, fresh_bytes, seq=2, seq_getter=lambda: current_seq))
            self.assertFalse(_write_dashboard_state_cache(cache_path, ws.project_id, sig, csig, stale_bytes, seq=1, seq_getter=lambda: current_seq))
            self.assertEqual(json.loads(cache_path.read_bytes().splitlines()[1].decode("utf-8"))["marker"], "fresh")

            srv_err = create_dashboard_server([ev1], port=0, project_path=str(proj), workspace_root=ws_root)
            try:
                srv_err._hydration_ready.set()
                with patch("project_compass.web_server.atomic_write_bytes", side_effect=OSError("disk full")):
                    srv_err._maybe_persist_dashboard_cache({"evidence": []})
                    time.sleep(0.08)
                self.assertIsNone(srv_err._last_saved_cache_sigs)
            finally:
                srv_err.server_close()

    def test_unhydrated_same_project_activate_scan_status_and_since_version(self) -> None:
        from urllib.request import Request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            (proj / "README.md").write_text("# Hydrate Seam\n", encoding="utf-8")
            ws_root = root / ".project-memory"
            ws = ProjectWorkspace(ws_root, proj)
            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ev1 = EvidenceEvent("ev-h1", "s1", "fang", "user_message", "接缝测试", t0, {"member_id": "fang"})
            ws.save([ev1], complete_scan=True)

            full_state = build_dashboard_state([ev1], project_path=str(proj))
            full_state["project_scan"] = {"enabled": True, "last_checked_at": "2026-12-01T09:00:00+00:00"}
            save_dashboard_state_cache_async(ws, ws.state_stat_signature(), _code_index_stat_signature(ws), full_state)
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline and load_dashboard_state_cache(ws) is None:
                time.sleep(0.02)

            with patch.dict(os.environ, {"SAMPLE_MODE": "false", "COMPASS_ANTIGRAVITY_BRAIN_DIR": str(root / "empty-brain")}):
                srv = build_sidecar_server(proj, port=0, workspace_root=ws_root, defer_intake=True)
                try:
                    self.assertIsNotNone(srv.project_scan_job)
                    self.assertFalse(srv._hydration_ready.is_set())
                    port = int(srv.server_address[1])
                    t_serve = threading.Thread(target=srv.serve_forever, daemon=True)
                    t_serve.start()

                    # 1. ?since_version=0 before hydration keeps cached project_scan enabled=True
                    with urlopen(f"http://127.0.0.1:{port}/api/state?since_version=0", timeout=2) as resp:
                        delta = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(delta["unchanged"])
                    self.assertTrue(delta["project_scan"]["enabled"])

                    # 2. scan-status before hydration does NOT call _sync_workspace_if_changed
                    with patch.object(srv, "_sync_workspace_if_changed", side_effect=AssertionError("must not sync before hydration")):
                        with urlopen(f"http://127.0.0.1:{port}/api/projects/scan-status", timeout=2) as resp:
                            scan_st = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(scan_st["state"], "idle")

                    # 3. Same-project activate waits for hydration cleanly without deadlocking on state_lock
                    entered_bundle = threading.Event()
                    release_bundle = threading.Event()
                    import project_compass.web_server as ws_mod
                    orig_bundle = ws_mod._load_workspace_bundle

                    def slow_bundle(*args, **kwargs):
                        entered_bundle.set()
                        release_bundle.wait(timeout=3.0)
                        return orig_bundle(*args, **kwargs)

                    with patch("project_compass.web_server._load_workspace_bundle", side_effect=slow_bundle):
                        srv.start_deferred_hydration_and_intake(ws_root, str(proj.resolve()))
                        self.assertTrue(entered_bundle.wait(timeout=2.0))
                        result_box: list[dict] = []

                        def call_activate():
                            req = Request(
                                f"http://127.0.0.1:{port}/api/projects/activate",
                                data=json.dumps({"project_path": str(proj)}).encode("utf-8"),
                                headers={"Content-Type": "application/json"},
                                method="POST",
                            )
                            with urlopen(req, timeout=4) as r:
                                result_box.append(json.loads(r.read().decode("utf-8")))

                        t_act = threading.Thread(target=call_activate, daemon=True)
                        t_act.start()
                        time.sleep(0.08)
                        release_bundle.set()
                        t_act.join(timeout=4.0)

                    self.assertEqual(len(result_box), 1)
                    self.assertTrue(srv._hydration_ready.is_set())
                    self.assertIsNotNone(srv.review_callback)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_workspace_epoch_a_b_a_switch_guard_and_worker_error_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_a = root / "proj_a"
            proj_b = root / "proj_b"
            proj_a.mkdir()
            proj_b.mkdir()
            (proj_a / "README.md").write_text("# A\n", encoding="utf-8")
            (proj_b / "README.md").write_text("# B\n", encoding="utf-8")
            ws_root_a = proj_a / ".project-memory"
            ws_a = ProjectWorkspace(ws_root_a, proj_a)
            t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
            ev_old_a = EvidenceEvent("ev-old-a", "s1", "fang", "user_message", "OLD_A", t0)
            ws_a.save([ev_old_a], complete_scan=True)
            save_dashboard_state_cache_async(ws_a, ws_a.state_stat_signature(), _code_index_stat_signature(ws_a), build_dashboard_state([ev_old_a], project_path=str(proj_a)))
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline and load_dashboard_state_cache(ws_a) is None:
                time.sleep(0.02)

            with patch.dict(os.environ, {"SAMPLE_MODE": "false", "COMPASS_ANTIGRAVITY_BRAIN_DIR": str(root / "empty-brain")}):
                # 1. A -> B -> A must reject stale worker from epoch 0 even though path == A again
                srv = build_sidecar_server(proj_a, port=0, workspace_root=ws_root_a, defer_intake=True)
                try:
                    entered_old = threading.Event()
                    release_old = threading.Event()
                    import project_compass.web_server as ws_mod
                    orig_bundle = ws_mod._load_workspace_bundle

                    def gated_bundle(wsr, res, **kwargs):
                        if not entered_old.is_set() and res == proj_a.resolve():
                            entered_old.set()
                            release_old.wait(timeout=3.0)
                        return orig_bundle(wsr, res, **kwargs)

                    with patch("project_compass.web_server._load_workspace_bundle", side_effect=gated_bundle):
                        srv.start_deferred_hydration_and_intake(ws_root_a, str(proj_a.resolve()))
                        self.assertTrue(entered_old.wait(timeout=2.0))
                        # Switch A -> B -> A while old worker is parked
                        srv.activate_project_workspace(str(proj_b))
                        # Mutate A on disk so newer A has ev-new-a
                        ev_new_a = EvidenceEvent("ev-new-a", "s1", "fang", "user_message", "NEW_A", t0)
                        ws_a.save([ev_new_a], complete_scan=True)
                        srv.activate_project_workspace(str(proj_a), workspace_root=ws_root_a)
                        self.assertTrue(any(e.id == "ev-new-a" for e in srv.dashboard_events))
                        release_old.set()
                        time.sleep(0.15)
                        self.assertTrue(any(e.id == "ev-new-a" for e in srv.dashboard_events))
                finally:
                    srv.server_close()

                # 2. Worker failure writes readable error into intake_status
                save_dashboard_state_cache_async(ws_a, ws_a.state_stat_signature(), _code_index_stat_signature(ws_a), build_dashboard_state([ev_new_a], project_path=str(proj_a)))
                deadline = time.perf_counter() + 2.0
                while time.perf_counter() < deadline and load_dashboard_state_cache(ws_a) is None:
                    time.sleep(0.02)
                srv_fail = build_sidecar_server(proj_a, port=0, workspace_root=ws_root_a, defer_intake=True)
                try:
                    self.assertFalse(srv_fail._hydration_ready.is_set())
                    with patch("project_compass.web_server._load_workspace_bundle", side_effect=OSError("corrupt disk")):
                        srv_fail.start_deferred_hydration_and_intake(ws_root_a, str(proj_a.resolve()))
                        srv_fail.ensure_hydrated(timeout=3.0)
                    self.assertTrue(srv_fail._hydration_ready.is_set())
                    self.assertIn("工作区加载失败", srv_fail.intake_status.get("error", ""))
                finally:
                    srv_fail.server_close()

    def test_post_refresh_and_wire_endpoints_enforce_compaction(self) -> None:
        from urllib.request import Request

        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        events = [
            EvidenceEvent(f"ev-t-{i}", "s1", "antigravity", "tool_result", f"tool log {i}", t0, {"member_id": "fang"})
            for i in range(720)
        ]
        events.append(EvidenceEvent("ev-u-1", "s1", "fang", "user_message", "决定走紧凑线缆协议", t0, {"member_id": "fang"}))
        srv = create_dashboard_server(
            events,
            port=0,
            refresh_callback=lambda: {"enabled": True, "channel": "antigravity", "updated": False},
        )
        try:
            port = int(srv.server_address[1])
            t_serve = threading.Thread(target=srv.serve_forever, daemon=True)
            t_serve.start()
            req = Request(
                f"http://127.0.0.1:{port}/api/refresh",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(payload.get("evidence_catalog_trimmed"))
            self.assertEqual(payload.get("evidence_catalog_total"), 721)
            self.assertLess(len(payload["evidence"]), 250)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_derived_context_reparse_point_junction_guard_and_pid_tid_atomic_write(self) -> None:
        from project_compass.evidence_filters import atomic_write_text

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            outside = root / "outside"
            proj.mkdir()
            outside.mkdir()
            (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

            link_path = proj / "escape_dir"
            created_reparse = False
            if os.name == "nt":
                try:
                    import _winapi
                    _winapi.CreateJunction(str(link_path), str(outside))
                    created_reparse = True
                except (ImportError, OSError):
                    pass
            if not created_reparse:
                try:
                    os.symlink(str(outside), str(link_path), target_is_directory=True)
                    created_reparse = True
                except OSError:
                    pass

            if created_reparse:
                with self.assertRaises(derived_ctx_mod.DerivedContextError):
                    derived_ctx_mod._validate_project_ref(
                        "escape_dir/secret.py",
                        "source_ref",
                        proj,
                        _resolved_root=proj.resolve(),
                        _resolved_dir_cache={},
                    )
                with self.assertRaises(derived_ctx_mod.DerivedContextError):
                    derived_ctx_mod._validate_project_ref(
                        "escape_dir",
                        "source_ref",
                        proj,
                        _resolved_root=proj.resolve(),
                        _resolved_dir_cache={},
                    )

            # Verify atomic_write_text uses .{pid}.{tid}.tmp temp file naming
            seen_temps: list[str] = []
            orig_replace = Path.replace

            def spy_replace(self_path, target):
                seen_temps.append(self_path.name)
                return orig_replace(self_path, target)

            target_file = root / "freshness.json"
            with patch.object(Path, "replace", spy_replace):
                atomic_write_text(target_file, '{"ok":true}')
            self.assertEqual(len(seen_temps), 1)
            self.assertRegex(seen_temps[0], rf"^freshness\.json\.{os.getpid()}\.\d+\.tmp$")

    def test_activity_stream_cross_window_chained_pairing_and_preview_boundary(self) -> None:
        from datetime import timedelta

        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        events: list[EvidenceEvent] = []
        # Create an old chain ev-old-1 <-> ev-old-2 far before cutoff_ts, plus 500 events, and a newest event pointing back
        events.append(
            EvidenceEvent(
                "ev-old-1",
                "s1",
                "antigravity",
                "tool_call",
                "Run pytest",
                t0,
                {"member_id": "fang", "tool": "run_command", "paired_evidence_id": "ev-old-2"},
            )
        )
        events.append(
            EvidenceEvent(
                "ev-old-2",
                "s1",
                "antigravity",
                "tool_result",
                "1 passed",
                t0 + timedelta(seconds=1),
                {"member_id": "fang", "tool": "run_command", "exit_code": 0, "paired_evidence_id": "ev-old-1"},
            )
        )
        for i in range(1, 520):
            ts = t0 + timedelta(seconds=10 + i)
            if i % 20 == 0:
                events.append(EvidenceEvent(f"u-{i}", "s1", "fang", "user_message", f"milestone {i}", ts, {"member_id": "fang"}))
            else:
                events.append(
                    EvidenceEvent(
                        f"t-{i}",
                        "s1",
                        "antigravity",
                        "tool_result",
                        f"Read mod_{i}.py",
                        ts,
                        {"member_id": "fang", "tool": "read_file", "exit_code": 0},
                    )
                )
        # Newest event points one-way to ev-old-2 across window boundary
        events.append(
            EvidenceEvent(
                "ev-newest-link",
                "s1",
                "fang",
                "user_message",
                "引用旧运行结果",
                t0 + timedelta(seconds=600),
                {"member_id": "fang", "paired_evidence_id": "ev-old-2"},
            )
        )
        windowed = build_session_activity_stream(events, limit=15)
        full = build_session_activity_stream(events, limit=len(events))[:15]
        self.assertEqual(windowed, full)

        # _preview boundary: exact length limit with trailing whitespace beyond limit*4 must not add ellipsis
        exact_text = ("a" * 240) + (" " * 900)
        self.assertEqual(_preview(exact_text, limit=240), "a" * 240)
        self.assertEqual(_preview(("a" * 241) + (" " * 900), limit=240), ("a" * 239) + "…")

    def test_compact_project_context_tail_error_source_stale_and_prefix_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "ctx-proj"
            proj.mkdir()
            ctx = ProjectContext.for_project(proj, "fang", "s1", "codex")
            tail_fail_ev = EvidenceEvent(
                "ev-tail-fail",
                "s1",
                "fang",
                "tool_result",
                ("ok step line\n" * 80) + "\nFAILED tests/test_auth.py::test_token\n",
                datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
                {},
            )
            ok_ev = EvidenceEvent(
                "ev-ok-latest",
                "s1",
                "fang",
                "tool_result",
                "all green " * 40,
                datetime(2026, 12, 1, 9, 1, tzinfo=timezone.utc),
                {"exit_code": 0},
            )
            state = {
                "team": {
                    "facts": [
                        {
                            "id": "f-acc-1",
                            "kind": "decision",
                            "subject_key": "arch.cache",
                            "value": "采用双层快照缓存",
                            "status": "accepted",
                            "source_state": {"status": "replaced"},
                        }
                    ],
                    "conflicts": [],
                }
            }
            compact = build_compact_project_context(ctx, state, [tail_fail_ev, ok_ev])
            self.assertTrue(compact["accepted_facts"][0].get("source_stale"))
            self.assertEqual(compact["spills"][0]["id"], "ev-tail-fail")
            keys = list(compact.keys())
            self.assertLess(keys.index("accepted_facts"), keys.index("spills"))
            self.assertLess(keys.index("spills"), keys.index("inline"))
            self.assertLess(keys.index("inline"), keys.index("nudge_lines"))

    def test_latest_state_snapshot_concurrent_reset_toctou_safety(self) -> None:
        raw_cached = json.dumps(
            {"evidence": [], "project": {"evidence_count": 0, "fact_count": 0}, "stale_marker": True},
            ensure_ascii=False,
        ).encode("utf-8")
        srv = create_dashboard_server([], port=0, initial_cached_snapshot=raw_cached)
        try:
            self.assertFalse(srv._hydration_ready.is_set())
            self.assertIsNone(srv._latest_state_snapshot_cache)

            orig_loads = json.loads

            def interleaved_loads(s, *args, **kwargs):
                res = orig_loads(s, *args, **kwargs)
                # Simulate _worker finishing and calling _reset_state_caches() mid-decode
                with srv.state_lock:
                    srv._reset_state_caches(bump_version=True)
                    srv._hydration_ready.set()
                return res

            with patch("project_compass.web_server.json.loads", side_effect=interleaved_loads):
                snap = srv._latest_state_snapshot

            self.assertIsNone(snap)
            self.assertIsNone(srv._initial_cached_state_bytes)
            self.assertIsNone(srv._latest_state_snapshot_cache)

            # Stress-test concurrent _latest_state_snapshot reads against _reset_state_caches()
            errors: list[BaseException] = []
            for _ in range(40):
                srv._hydration_ready.clear()
                srv._latest_state_snapshot_cache = None
                srv._initial_cached_state_bytes = raw_cached
                barrier = threading.Barrier(2)

                def reader():
                    try:
                        barrier.wait(timeout=1.0)
                        _ = srv._latest_state_snapshot
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                def resetter():
                    try:
                        barrier.wait(timeout=1.0)
                        with srv.state_lock:
                            srv._reset_state_caches(bump_version=True)
                            srv._hydration_ready.set()
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                t1 = threading.Thread(target=reader, daemon=True)
                t2 = threading.Thread(target=resetter, daemon=True)
                t1.start()
                t2.start()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)
                self.assertEqual(errors, [])
                self.assertIsNone(srv._latest_state_snapshot_cache)
        finally:
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
