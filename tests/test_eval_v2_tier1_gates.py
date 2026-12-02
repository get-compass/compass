"""Eval v2.0 Tier 1 deterministic CI hard gates."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import unittest

from project_compass.code_index import build_code_index
from project_compass.derived_context import DerivedContext
from project_compass.eval.corpus import load_corpus
from project_compass.eval.gold import GoldQuestion
from project_compass.eval.layers.l1_structure import run_structure
from project_compass.eval.layers.l4_contract import load_contract_cases, run_contract
from project_compass.eval.scorers import score_answer
from project_compass.eval.tracks_v16 import _score_predictions
from project_compass.mcp_server import TOOL_DEFINITIONS
from project_compass.mcp_setup import render_agent_rules_snippet
from project_compass.models import EvidenceEvent
from project_compass.plugin_protocol import (
    MAX_COMPACT_SPILLS,
    ProjectContext,
    build_compact_project_context,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read_pyproject_dependencies(pyproject_path: Path) -> list[str]:
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:
        text = pyproject_path.read_text(encoding="utf-8")
        match = re.search(r"dependencies\s*=\s*\[(.*?)\]", text, re.DOTALL)
        assert match is not None, "dependencies field missing from pyproject.toml"
        body = match.group(1).strip()
        if not body:
            return []
        return [item.strip().strip("\"'") for item in body.split(",") if item.strip()]
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    return list((data.get("project") or {}).get("dependencies") or [])


class EvalV2Tier1GatesTests(unittest.TestCase):
    def test_zero_runtime_dependencies_red_line(self) -> None:
        deps = _read_pyproject_dependencies(REPO_ROOT / "pyproject.toml")
        self.assertEqual(deps, [], f"Compass core must keep zero runtime deps, got: {deps}")

    def test_token_and_payload_byte_budgets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "budget-proj"
            project_path.mkdir()
            ctx = ProjectContext.for_project(project_path, "fang", "s-budget", "codex")
            events = [
                EvidenceEvent(
                    f"ev-{i:04d}",
                    "s-budget",
                    "fang",
                    "command_execution",
                    f"output line {i}: " + ("z" * 300),
                    datetime(2026, 11, 30, tzinfo=timezone.utc),
                    {"exit_code": 0},
                )
                for i in range(1000)
            ]
            compact = build_compact_project_context(ctx, {"team": {"facts": [], "conflicts": []}}, events)
            self.assertLessEqual(len(compact["spills"]), MAX_COMPACT_SPILLS)
            payload_bytes = len(json.dumps(compact, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(payload_bytes, 6000)

        schema_bytes = len(json.dumps(TOOL_DEFINITIONS, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(schema_bytes, 6800)

        rules_bytes = len(render_agent_rules_snippet().encode("utf-8"))
        self.assertLessEqual(rules_bytes, 2400)

    def test_non_vacuous_conflict_micro_corpus_and_vacuous_rejection(self) -> None:
        conflict_corpus = load_corpus(REPO_ROOT / "tests/fixtures/benchmark/conflict-micro")
        res = run_structure(conflict_corpus, require_conflicts=True)
        self.assertTrue(res.passed, f"conflict-micro failed L1: {res.metrics}")
        self.assertGreaterEqual(len(res.details["conflicted_subjects"]), 3)
        self.assertFalse(any("vacuous" in note for note in res.notes))

        zero_conflict_corpus = load_corpus(REPO_ROOT / "tests/fixtures/benchmark/easy-course-picker")
        vacuous_fail = run_structure(zero_conflict_corpus, require_conflicts=True)
        self.assertFalse(vacuous_fail.passed)
        self.assertEqual(vacuous_fail.metric("conflict_visibility").value, 0.0)

    def test_l4_index_freshness_detects_stale_source_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            core_py = root / "pkg" / "core.py"
            caller_py = root / "pkg" / "caller.py"
            core_py.write_text("def target():\n    return 1\n", encoding="utf-8")
            caller_py.write_text("from pkg.core import target\n\ndef drive():\n    return target()\n", encoding="utf-8")

            payload = build_code_index(root, project_id="fresh-test")
            context = DerivedContext.from_understand_anything(payload, project_id="fresh-test", project_root=str(root))
            cases_path = root / "contracts.json"
            cases_path.write_text(
                json.dumps({
                    "format": "project-compass-eval-contracts",
                    "version": 1,
                    "cases": [{
                        "id": "c1",
                        "symbol": "target",
                        "source_ref": "pkg/core.py",
                        "expected_caller_modules": ["pkg/caller.py"],
                        "expected_callee_modules": [],
                    }],
                }),
                encoding="utf-8",
            )
            cases = load_contract_cases(cases_path)

            fresh_res = run_contract(context, cases, source_root=root)
            self.assertTrue(fresh_res.passed)
            self.assertEqual(fresh_res.metric("index_freshness").value, 1.0)

            # Mutate source without rebuilding index -> must fail index_freshness
            core_py.write_text("def target():\n    return 2\n", encoding="utf-8")
            stale_res = run_contract(context, cases, source_root=root)
            self.assertFalse(stale_res.passed)
            self.assertEqual(stale_res.metric("index_freshness").value, 0.0)

    def test_one_to_one_milestone_matching_and_strict_citation_scoring(self) -> None:
        milestones = [
            {
                "id": "ms-1",
                "stage": "settled",
                "keywords": ["纯本地", "确定性"],
            },
            {
                "id": "ms-2",
                "stage": "settled",
                "keywords": ["纯本地", "确定性"],
            },
        ]
        single_fact = [{
            "id": "f-only-1",
            "author": "fang",
            "kind": "decision",
            "value": "采用纯本地确定性方案",
            "decision_context": {"stage": "settled"},
        }]
        scored = _score_predictions(single_fact, milestones, check_causal=True)
        self.assertEqual(scored["true_positives"], 1)
        self.assertEqual(scored["recall"], 0.5)

        q = GoldQuestion(
            id="q-strict",
            scope="team",
            question="采用什么方案？",
            evidence_ids=("ev-1001",),
            required_terms=("纯本地",),
        )
        no_cite = score_answer("采用纯本地确定性方案。", q, require_citation=True)
        self.assertFalse(no_cite.has_citation)
        self.assertFalse(no_cite.cited_known_evidence)
        self.assertFalse(no_cite.correct)

        with_cite = score_answer("采用纯本地确定性方案。[ev-1001]", q, require_citation=True)
        self.assertTrue(with_cite.has_citation)
        self.assertTrue(with_cite.correct)

    def test_narrow_viewport_css_never_inverts_stage_column_above_goal(self) -> None:
        css = (REPO_ROOT / "src/project_compass/web/styles.css").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"\.stage-column\s*\{\s*order\s*:\s*-1", css),
            "Narrow viewport CSS must not invert .stage-column above .goal-surface",
        )

    def test_narrow_viewport_quick_note_bar_never_stretches_column_with_flex_basis(self) -> None:
        css = (REPO_ROOT / "src/project_compass/web/styles.css").read_text(encoding="utf-8")
        stripped = re.sub(r"/\*[\s\S]*?\*/", " ", css)
        narrow_blocks: list[str] = []
        for match in re.finditer(r"@media\s*\(\s*max-width\s*:[^)]+\)\s*\{", stripped, re.IGNORECASE):
            depth = 0
            start = match.end() - 1
            for idx in range(start, len(stripped)):
                if stripped[idx] == "{":
                    depth += 1
                elif stripped[idx] == "}":
                    depth -= 1
                    if depth == 0:
                        narrow_blocks.append(stripped[start + 1 : idx])
                        break

        self.assertTrue(narrow_blocks, "Expected at least one @media (max-width: ...) block in styles.css")
        quick_note_rules: list[str] = []
        for block in narrow_blocks:
            for rule in re.finditer(r"\.quick-note-bar\s*\{([^}]*)\}", block):
                quick_note_rules.append(rule.group(1))

        self.assertTrue(quick_note_rules, "Expected .quick-note-bar rule inside narrow @media block")
        self.assertTrue(
            any(re.search(r"\bflex\s*:\s*0\s+0\s+auto\b", rule) for rule in quick_note_rules),
            "Narrow .quick-note-bar must preserve flex: 0 0 auto so column stacking never stretches height",
        )
        for rule in quick_note_rules:
            if re.search(r"\bflex-direction\s*:\s*column\b", rule, re.IGNORECASE):
                self.assertIsNone(
                    re.search(r"\bflex-basis\s*:\s*(?!auto\b|0\b)[^;\s]+", rule, re.IGNORECASE),
                    f"Narrow .quick-note-bar combines column direction with non-auto flex-basis: {rule!r}",
                )
                self.assertIsNone(
                    re.search(r"\bflex\s*:\s*\S+\s+\S+\s+(?!auto\b|0\b)[^;\s]+", rule, re.IGNORECASE),
                    f"Narrow .quick-note-bar combines column direction with stretched flex shorthand: {rule!r}",
                )


if __name__ == "__main__":
    unittest.main()
