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

from project_compass.local_plugin import cold_start_bootstrap_workspace
from project_compass.models import EvidenceEvent, EvidenceRelation, EvidenceRelationMethod, EvidenceRelationStatus
from project_compass.project_workspace import ProjectWorkspace
from project_compass.sidecar_backend import build_sidecar_server
from project_compass.transcript_watcher import AutoTranscriptIntake, TranscriptWatcher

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

            self.assertLess(elapsed, 0.5, f"Tail-trimmed sync took too long: {elapsed:.3f}s")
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


if __name__ == "__main__":
    unittest.main()
