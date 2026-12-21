"""Unit tests for Compass v2 minimal ledger (zero-intrusion, incremental sync, Chinese FTS5, rebuild)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from project_compass.v2_ledger import (
    _format_brief_text,
    build_brief,
    ignore_session,
    project_store_dir,
    read_source_ref,
    rebuild_index,
    search_entries,
    sync_project,
    unignore_session,
)


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    path.write_text(text, encoding="utf-8")


class TestV2Ledger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.v2_home = self.root / "compass_home"
        self.project = self.root / "测试漫剧"
        self.project.mkdir(parents=True)
        (self.project / "scene.py").write_text("print('hi')\n", encoding="utf-8")
        self.brain = self.root / "brain"
        self.codex = self.root / "codex"
        self._env = patch.dict(os.environ, {"COMPASS_V2_HOME": str(self.v2_home)}, clear=False)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _seed_logs(self) -> tuple[Path, Path]:
        now = datetime.now(timezone.utc).isoformat()
        proj_str = str(self.project)
        # 1. Valid AGY session (>= 2 full path hits + user/assistant)
        agy_ok = self.brain / "sess-ok" / ".system_generated" / "logs" / "transcript.jsonl"
        long_text = "我们决定推翻第一版方案，改用轻量的分镜队列。" + ("补充细节。" * 450)
        _write_jsonl(agy_ok, [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": now, "content": f"<USER_REQUEST>看看 {proj_str} 里的分镜</USER_REQUEST>"},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": now, "content": ""},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": now, "content": f"已在 {proj_str} 定位到问题。{long_text}"},
        ])
        # 2. Unrelated cron mentioning name only twice
        agy_noise = self.brain / "sess-cron" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(agy_noise, [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": now, "content": "今日新闻里提到测试漫剧一次，又提测试漫剧一次。"},
        ])
        # 3. Subagent transcript
        agy_sub = self.brain / "sess-sub" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(agy_sub, [
            {"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": now, "content": f"call the finish tool with your result {proj_str} {proj_str}"},
        ])
        # 4. Valid Codex session with system injection skipped
        cdx_ok = self.codex / "2026" / "rollout-ok.jsonl"
        _write_jsonl(cdx_ok, [
            {"type": "session_meta", "timestamp": now, "payload": {"id": "cdx-1", "cwd": proj_str}},
            {"type": "response_item", "timestamp": now, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n忽略"}]}},
            {"type": "response_item", "timestamp": now, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "帮我检查字幕时间轴"}]}},
            {"type": "response_item", "timestamp": now, "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "字幕时间轴存在两秒偏移。"}]}},
        ])
        # 5. Unrelated Codex session
        cdx_other = self.codex / "2026" / "rollout-other.jsonl"
        _write_jsonl(cdx_other, [
            {"type": "session_meta", "timestamp": now, "payload": {"id": "cdx-other", "cwd": str(self.root / "别的项目")}},
            {"type": "response_item", "timestamp": now, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "别的项目的问题"}]}},
        ])
        return agy_ok, cdx_ok

    def test_discovery_filtering_and_zero_intrusion(self) -> None:
        self._seed_logs()
        before = sorted(p.name for p in self.project.iterdir())
        summary = sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        after = sorted(p.name for p in self.project.iterdir())
        self.assertEqual(before, after)
        self.assertEqual(summary["agy_sessions"], 1)
        self.assertEqual(summary["codex_sessions"], 1)
        # 2 from AGY (empty planner skipped) + 2 from Codex (AGENTS.md injection skipped)
        self.assertEqual(summary["new_entries"], 4)
        self.assertEqual(summary["total_entries"], 4)

    def test_incremental_sync_and_truncation_reset(self) -> None:
        agy_ok, _ = self._seed_logs()
        sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        second = sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        self.assertEqual(second["new_entries"], 0)

        now = datetime.now(timezone.utc).isoformat()
        with agy_ok.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": now, "content": "再补一句新需求"}, ensure_ascii=False) + "\n")
        third = sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        self.assertEqual(third["new_entries"], 1)
        self.assertEqual(third["total_entries"], 5)

        # Truncate and rewrite smaller file -> cursor resets cleanly without duplicating existing id
        _write_jsonl(agy_ok, [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": now, "content": f"重写后的 {self.project} {self.project} 记录"},
        ])
        fourth = sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        self.assertEqual(fourth["new_entries"], 1)

    def test_chinese_search_rebuild_read_ref_and_brief(self) -> None:
        self._seed_logs()
        sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)

        # 2-char Chinese search (LIKE fallback)
        hits_2 = search_entries(self.project, "字幕")
        self.assertEqual(len(hits_2), 2)

        # 4-char Chinese search (FTS5 trigram)
        hits_4 = search_entries(self.project, "推翻第一版")
        self.assertEqual(len(hits_4), 1)
        ref = hits_4[0]["source_ref"]

        # Read full untruncated original text
        full = read_source_ref(ref)
        self.assertIn("补充细节。", full["text"])
        self.assertGreater(len(full["text"]), 2000)

        # Delete sqlite index and rebuild losslessly from ledger.jsonl
        store_dir = project_store_dir(self.project)
        (store_dir / "index.sqlite").unlink()
        rebuilt_count = rebuild_index(store_dir)
        self.assertEqual(rebuilt_count, 4)
        self.assertEqual(len(search_entries(self.project, "推翻第一版")), 1)

        # Non-git brief includes recent_modified files and both sessions
        brief = build_brief(self.project, days=7)
        self.assertEqual(brief["total_active_sessions"], 2)
        self.assertFalse(brief["workspace"]["is_git"])
        self.assertTrue(any(f["path"] == "scene.py" for f in brief["workspace"]["recent_modified"]))

    def test_secret_redaction_preserves_lines_and_source_ref(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        proj_str = str(self.project)
        agy_sec = self.brain / "sess-sec" / ".system_generated" / "logs" / "transcript.jsonl"
        fake_sk = "sk" + "-" + "1234567890abcdefghijklmnop"
        fake_gh = "ghp" + "_" + "1234567890abcdefghijklmnop"
        fake_kv = "my_super_secret_token_value_12345"
        secret_msg = (
            f"在 {proj_str} 配置示例：\n"
            f"OPENAI_API_KEY={fake_sk}\n"
            f"GH={fake_gh}\n"
            f"api_key={fake_kv}\n"
            "结尾正常说明"
        )
        _write_jsonl(agy_sec, [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": now, "content": f"<USER_REQUEST>{proj_str}\n{secret_msg}</USER_REQUEST>"},
        ])
        sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        hits = search_entries(self.project, "结尾正常说明")
        self.assertEqual(len(hits), 1)
        self.assertNotIn(fake_sk[:13], hits[0]["text"])
        self.assertNotIn(fake_gh[:14], hits[0]["text"])
        self.assertNotIn(fake_kv, hits[0]["text"])
        self.assertIn("[REDACTED]", hits[0]["text"])
        self.assertTrue(hits[0]["source_ref"].endswith("#L1"))

        full = read_source_ref(hits[0]["source_ref"])
        self.assertNotIn(fake_sk[:13], full["text"])
        self.assertEqual(full["text"].count("\n"), f"{proj_str}\n{secret_msg}".count("\n"))

    def test_ignore_and_unignore_session_with_transparent_notice(self) -> None:
        self._seed_logs()
        sync_project(self.project, brain_dir=self.brain, codex_dir=self.codex)
        ignore_session(self.project, "cdx-")
        brief_hidden = build_brief(self.project, days=7)
        self.assertEqual(brief_hidden["total_active_sessions"], 1)
        self.assertEqual(brief_hidden["ignored_count"], 1)
        rendered = _format_brief_text(brief_hidden)
        self.assertIn("已隐藏 1 个杂项会话", rendered)

        unignore_session(self.project, "cdx-")
        brief_restored = build_brief(self.project, days=7)
        self.assertEqual(brief_restored["total_active_sessions"], 2)
        self.assertEqual(brief_restored["ignored_count"], 0)


if __name__ == "__main__":
    unittest.main()
