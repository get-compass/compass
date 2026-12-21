"""Strict validation tests for completion_gate test_evidence_ids anti-fabrication."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import patch

from project_compass.completion_gate import evaluate_completion_gate
from project_compass.models import EvidenceEvent


def _ev(
    event_id: str,
    kind: str,
    content: str = "ok",
    *,
    offset_sec: int = 0,
    metadata: dict | None = None,
) -> EvidenceEvent:
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    return EvidenceEvent(
        id=event_id,
        session_id="s-strict",
        author="tester",
        kind=kind,
        content=content,
        observed_at=base + timedelta(seconds=offset_sec),
        metadata=metadata if metadata is not None else {},
    )


class TestCompletionGateStrict(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"SAMPLE_MODE": "true"}, clear=False)
        self._env.start()
        self.state = {"team": {"facts": [], "conflicts": []}, "handoff_brief": {"focus_goal": {"value": "修完门禁"}}}

    def tearDown(self) -> None:
        self._env.stop()

    def test_fake_test_id_blocked_even_with_changed_files(self) -> None:
        res = evaluate_completion_gate(
            self.state,
            [],
            summary="完成",
            changed_files=["src/app.py"],
            test_evidence_ids=["test-fake-999"],
        )
        self.assertFalse(res["passed"])
        codes = {b["code"] for b in res["blockers"]}
        self.assertIn("invalid_test_evidence_ids", codes)
        self.assertTrue(any("test-fake-999" in b["message"] for b in res["blockers"]))

    def test_non_execution_user_message_id_blocked(self) -> None:
        msg = _ev("msg-1", "user_message", "我已经测过了")
        res = evaluate_completion_gate(
            self.state,
            [msg],
            changed_files=["src/app.py"],
            test_evidence_ids=["msg-1"],
        )
        self.assertFalse(res["passed"])
        self.assertTrue(any(b["code"] == "invalid_test_evidence_ids" for b in res["blockers"]))

    def test_mixed_valid_and_fake_ids_blocked(self) -> None:
        ok_ev = _ev("cmd-pass-2", "test_result", "OK", metadata={"exit_code": 0})
        res = evaluate_completion_gate(
            self.state,
            [ok_ev],
            changed_files=["src/app.py"],
            test_evidence_ids=["cmd-pass-2", "test-fake-999"],
        )
        self.assertFalse(res["passed"])
        self.assertTrue(any(b["code"] == "invalid_test_evidence_ids" for b in res["blockers"]))

    def test_missing_or_bool_exit_code_blocked(self) -> None:
        no_code = _ev("tr-none", "test_result", "OK", metadata={})
        bool_code = _ev("tr-bool", "test_result", "OK", metadata={"exit_code": False})
        for ev in (no_code, bool_code):
            with self.subTest(event_id=ev.id):
                res = evaluate_completion_gate(
                    self.state,
                    [ev],
                    changed_files=["src/app.py"],
                    test_evidence_ids=[ev.id],
                )
                self.assertFalse(res["passed"])
                self.assertTrue(any(b["code"] == "invalid_test_evidence_ids" for b in res["blockers"]))

    def test_nonzero_and_negative_exit_codes_blocked(self) -> None:
        fail_ev = _ev("tr-1", "test_result", "FAILED", metadata={"exit_code": 1})
        sig_ev = _ev("tr-sig", "test_result", "KILLED", metadata={"exit_code": -9})
        for ev in (fail_ev, sig_ev):
            with self.subTest(exit_code=ev.metadata["exit_code"]):
                res = evaluate_completion_gate(
                    self.state,
                    [ev],
                    changed_files=["src/app.py"],
                    test_evidence_ids=[ev.id],
                )
                self.assertFalse(res["passed"])
                self.assertTrue(any(b["code"] == "latest_verification_failed" for b in res["blockers"]))

    def test_duplicate_valid_id_deduped_and_passed(self) -> None:
        ok_ev = _ev("cmd-pass-2", "test_result", "OK", metadata={"exit_code": 0})
        res = evaluate_completion_gate(
            self.state,
            [ok_ev],
            changed_files=["src/app.py"],
            test_evidence_ids=["cmd-pass-2", " cmd-pass-2 "],
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["blockers"], [])

    def test_fallback_prefers_latest_test_result_and_rejects_blank_only_ids(self) -> None:
        pass_test = _ev("tr-ok", "test_result", "OK", offset_sec=1, metadata={"exit_code": 0})
        unrelated_grep = _ev("cmd-grep", "command_execution", "no match", offset_sec=5, metadata={"exit_code": 1})
        res_ok = evaluate_completion_gate(self.state, [pass_test, unrelated_grep], changed_files=["src/app.py"])
        self.assertTrue(res_ok["passed"])

        fail_test = _ev("tr-fail", "test_result", "FAIL", offset_sec=10, metadata={"exit_code": 1})
        res_fail = evaluate_completion_gate(self.state, [pass_test, fail_test], changed_files=["src/app.py"])
        self.assertFalse(res_fail["passed"])
        self.assertTrue(any(b["code"] == "latest_verification_failed" for b in res_fail["blockers"]))

        res_blank = evaluate_completion_gate(
            self.state,
            [pass_test],
            changed_files=["src/app.py"],
            test_evidence_ids=[""],
        )
        self.assertFalse(res_blank["passed"])
        self.assertTrue(any(b["code"] == "invalid_test_evidence_ids" for b in res_blank["blockers"]))

    def test_passed_test_older_than_code_change_blocked(self) -> None:
        pass_test = _ev("tr-old", "test_result", "OK", offset_sec=1, metadata={"exit_code": 0})
        code_edit = _ev("fc-new", "file_change", "edited app.py", offset_sec=10, metadata={"files": ["src/app.py"]})
        res = evaluate_completion_gate(
            self.state,
            [pass_test, code_edit],
            changed_files=["src/app.py"],
            test_evidence_ids=["tr-old"],
        )
        self.assertFalse(res["passed"])
        self.assertTrue(any(b["code"] == "verification_older_than_code_change" for b in res["blockers"]))

    def test_doc_only_change_after_passed_test_is_exempt(self) -> None:
        pass_test = _ev("tr-ok", "test_result", "OK", offset_sec=1, metadata={"exit_code": 0})
        doc_edit = _ev("fc-doc", "file_change", "updated docs", offset_sec=10, metadata={"files": ["DECISIONS.md", "docs/notes.txt"]})
        res = evaluate_completion_gate(
            self.state,
            [pass_test, doc_edit],
            changed_files=["src/app.py"],
            test_evidence_ids=["tr-ok"],
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["blockers"], [])


if __name__ == "__main__":
    unittest.main()
