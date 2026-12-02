"""Regression tests for Route A P0 fixes: bounded spills, hint cache isolation, and server default."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from project_compass.agent_hints import AsyncHintCache
from project_compass.investigator import investigate
from project_compass.models import EvidenceEvent
from project_compass.plugin_protocol import (
    MAX_COMPACT_SPILLS,
    ProjectContext,
    build_compact_project_context,
)
from project_compass.web_server import create_dashboard_server


class RouteABleedingFixesTests(unittest.TestCase):
    def test_compact_context_bounds_spills_prioritizes_failures_and_keeps_query_reachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "large-proj"
            project_path.mkdir()
            ctx = ProjectContext.for_project(project_path, "fang", "s-1", "codex")

            events: list[EvidenceEvent] = []
            for i in range(520):
                kind = "command_execution" if i % 2 == 0 else "test_result"
                meta = {"exit_code": 0}
                content = f"OK step {i}: " + ("x" * 240)
                if i == 12:
                    kind = "test_result"
                    meta = {"exit_code": 1}
                    content = "FAILED: test_auth_token_boundary\nTraceback: assertion error"
                elif i == 3:
                    kind = "command_execution"
                    meta = {"exit_code": 2}
                    content = "ERROR: build failed on missing module"
                events.append(
                    EvidenceEvent(
                        f"ev-{i:04d}",
                        "s-1",
                        "fang",
                        kind,
                        content,
                        datetime(2026, 11, 30, tzinfo=timezone.utc),
                        meta,
                    )
                )

            compact = build_compact_project_context(ctx, {"team": {"facts": [], "conflicts": []}}, events)
            self.assertEqual(len(compact["spills"]), MAX_COMPACT_SPILLS)
            self.assertEqual(compact["inline"]["spills_total"], 520)
            self.assertEqual(compact["inline"]["spills_omitted"], 520 - MAX_COMPACT_SPILLS)
            self.assertIn("query_state", compact["inline"]["spill_note"])
            self.assertNotIn("core_goal", compact["inline"])
            self.assertNotIn("nudge_lines", compact["inline"])

            # High-signal failures must be prioritized at the top even if older
            top_ids = [item["id"] for item in compact["spills"][:2]]
            self.assertEqual(top_ids, ["ev-0012", "ev-0003"])

            serialized = json.dumps(compact, ensure_ascii=False)
            self.assertLess(len(serialized.encode("utf-8")), 6000)

            # Older omitted record remains reachable via query_state / investigate
            omitted_id = "ev-0000"
            self.assertNotIn(omitted_id, [item["id"] for item in compact["spills"]])
            ans = investigate(events, omitted_id)
            self.assertIn(omitted_id, ans.evidence_ids)

    def test_async_hint_cache_disabled_cooldown_no_stale_leak_and_critical_local_priority(self) -> None:
        fake_key = "sk-" + "cp-mock-routea-000"
        calls: list[str] = []

        def fake_llm(_msgs, **_kwargs):
            calls.append("called")
            return (
                '{"abstain":false,"category":"推进建议","text":"可以继续补充更多单元测试覆盖边界。","evidence_id":"e-1"}',
                "",
            )

        state_a = {
            "project": {"evidence_count": 1, "read_only": False},
            "team": {"facts": [], "conflicts": []},
            "personal": {"fang": {"facts": [], "evidence_ids": ["e-1"]}},
            "evidence": [{"id": "e-1", "kind": "user_message", "content_preview": "目标"}],
            "handoff_brief": {},
        }

        with patch.dict(os.environ, {"COMPASS_LLM_API_KEY": fake_key, "SAMPLE_MODE": "false"}, clear=True):
            with patch("project_compass.agent_hints.chat_completion_text", side_effect=fake_llm):
                # 1. Default server mode enable_llm=False makes 0 LLM calls
                disabled_cache = AsyncHintCache(enable_llm=False)
                hints_disabled, gen_disabled = disabled_cache.get_or_schedule("rev-1", state_a, sample_mode=False)
                self.assertEqual(gen_disabled, 0)
                self.assertEqual(len(calls), 0)
                self.assertTrue(all(h.get("source") != "llm" for h in hints_disabled))

                # 2. When enabled, cooldown must NOT leak previous _last_llm_hint onto a newer revision
                cache = AsyncHintCache(cooldown_sec=60.0, enable_llm=True)
                cache.get_or_schedule("rev-a", state_a, sample_mode=False)
                for _ in range(30):
                    hints_a, gen_a = cache.get_or_schedule("rev-a", state_a, sample_mode=False)
                    if gen_a > 0 and any(h.get("source") == "llm" for h in hints_a):
                        break
                    time.sleep(0.02)
                self.assertEqual(len(calls), 1)

                state_b = json.loads(json.dumps(state_a))
                state_b["team"]["facts"].append({
                    "id": "f-new",
                    "kind": "decision",
                    "status": "accepted",
                    "value": "新增已确认决策触发新快照",
                    "short_title": "新增已确认决策",
                    "evidence_ids": ["e-1"],
                })
                state_b["evidence"].append({"id": "e-2", "kind": "user_message", "content_preview": "新变化"})
                state_b["project"]["evidence_count"] = 2
                hints_b, _ = cache.get_or_schedule("rev-b", state_b, sample_mode=False)
                self.assertEqual(len(calls), 1)
                self.assertFalse(any(h.get("source") == "llm" for h in hints_b))

        # 3. _merge_hints must not evict critical local alerts when >=3 exist
        critical_local = [
            {"id": "l1", "category": "风险提示", "text": "单测失败", "source": "local"},
            {"id": "l2", "category": "未验前提", "text": "前提未验证", "source": "local"},
            {"id": "l3", "category": "盲区预警", "text": "高扇入AST影响", "source": "local"},
        ]
        llm_hint = {"id": "llm-1", "category": "推进建议", "text": "泛化建议", "source": "llm"}
        merged = AsyncHintCache._merge_hints(critical_local, llm_hint)
        self.assertEqual([m["id"] for m in merged], ["l1", "l2", "l3"])

    def test_web_server_disables_async_llm_hints_by_default(self) -> None:
        ev = EvidenceEvent("e-1", "s-1", "fang", "user_message", "测试", datetime(2026, 11, 30, tzinfo=timezone.utc), {})
        with patch.dict(os.environ, {}, clear=True):
            srv = create_dashboard_server([ev], host="127.0.0.1", port=0)
            try:
                self.assertFalse(srv.hint_cache._enable_llm)
            finally:
                srv.server_close()

        with patch.dict(os.environ, {"COMPASS_ENABLE_ASYNC_LLM_HINTS": "1"}, clear=True):
            srv2 = create_dashboard_server([ev], host="127.0.0.1", port=0)
            try:
                self.assertTrue(srv2.hint_cache._enable_llm)
            finally:
                srv2.server_close()


if __name__ == "__main__":
    unittest.main()
