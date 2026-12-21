"""Tests for pulse_signals: git numstat parsing, AST live probes, sample mode, and ref checks."""

from __future__ import annotations

import pathlib
import tempfile
import unittest
from unittest.mock import patch

from project_compass.pulse_signals import (
    build_compass_pulse,
    parse_git_numstat_log,
    verify_pulse_evidence,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestPulseSignals(unittest.TestCase):
    def test_sample_mode_never_invokes_subprocess(self) -> None:
        with patch("project_compass.pulse_signals.subprocess.run") as mock_run:
            pulse = build_compass_pulse(REPO_ROOT, sample_mode=True)
            mock_run.assert_not_called()
        self.assertTrue(pulse["sample_mode"])
        self.assertEqual(pulse["schema_version"], 1)
        self.assertEqual(pulse["meta"]["unverified_refs"], [])
        self.assertEqual(len(pulse["cards"]), 4)

    def test_parse_git_numstat_handles_binary_renames_noise_and_fixes(self) -> None:
        raw = "\n".join([
            "COMMIT\ta1b2c3d\tfix: guard completion gate",
            "12\t4\tsrc/project_compass/{old_gate.py => completion_gate.py}",
            "-\t-\tassets/logo.png",
            "20\t2\tdocs/NOTES.md",
            "COMMIT\te4f5g6h\tfeat: add pulse module",
            "100\t0\tsrc/project_compass/pulse_signals.py",
            "COMMIT\ti7j8k9l\t修复 mcp 断线",
            "8\t2\tsrc/project_compass/mcp_server.py",
            "3\t1\tsrc/project_compass/mcp_server.py",
        ])
        ranked = parse_git_numstat_log(raw)
        paths = [item["path"] for item in ranked]
        self.assertNotIn("assets/logo.png", paths)
        self.assertNotIn("docs/NOTES.md", paths)
        self.assertIn("src/project_compass/completion_gate.py", paths)
        # mcp_server.py has 2 fix touches -> ranked first
        self.assertEqual(ranked[0]["path"], "src/project_compass/mcp_server.py")
        self.assertEqual(ranked[0]["fix_touches"], 2)
        self.assertEqual(ranked[0]["total_touches"], 2)

    def test_live_repo_pulse_detects_fixed_gate_and_advances_to_mcp_probe(self) -> None:
        pulse = build_compass_pulse(REPO_ROOT)
        self.assertIn("completion_gate_fake_ids", pulse["meta"]["resolved_probes"])
        self.assertEqual(pulse["meta"]["unverified_refs"], [])
        cards_by_id = {c["id"]: c for c in pulse["cards"]}
        self.assertIn("progress", cards_by_id)
        self.assertIn("blind_spot", cards_by_id)
        blind = cards_by_id["blind_spot"]
        self.assertEqual(blind["payload"]["probe_id"], "mcp_server_narrow_except")
        self.assertTrue(blind["payload"]["file_ref"].startswith("src/project_compass/mcp_server.py:"))
        self.assertTrue(len(blind["evidence"]) >= 1)
        # Ensure AST dynamically located an exact valid line in mcp_server.py
        mcp_lines = (REPO_ROOT / "src/project_compass/mcp_server.py").read_text(encoding="utf-8").splitlines()
        first_line = blind["evidence"][0]["line_start"]
        self.assertGreaterEqual(first_line, 1)
        self.assertLessEqual(first_line, len(mcp_lines))
        self.assertIn("except", mcp_lines[first_line - 1])

    def test_dynamic_card_count_shrinks_and_unverified_refs_are_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # Empty non-git repo with no probes open and no dead_ends -> only 1 progress card
            pulse = build_compass_pulse(root, dead_end_records=[])
            self.assertEqual([c["id"] for c in pulse["cards"]], ["progress"])
            self.assertEqual(pulse["meta"]["open_blind_spots"], 0)

            # Inject a bogus out-of-range ref and verify it is stripped and recorded
            real_file = root / "hello.py"
            real_file.write_text("x = 1\n", encoding="utf-8")
            pulse["cards"][0]["evidence"].append(
                {"label": "bad line", "path": "hello.py", "line_start": 999, "line_end": 999}
            )
            verified = verify_pulse_evidence(pulse, root)
            self.assertEqual(len(verified["meta"]["unverified_refs"]), 1)
            self.assertEqual(verified["meta"]["unverified_refs"][0]["reason"], "line_out_of_range")
            self.assertFalse(any(e.get("label") == "bad line" for e in verified["cards"][0]["evidence"]))


if __name__ == "__main__":
    unittest.main()
