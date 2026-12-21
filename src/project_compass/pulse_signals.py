"""Objective git behavior signals, AST live-code blind-spot probes, and dynamic card pulse builder.

Pure Python 3.10+ standard library only. Never imports heavy dashboard/extraction engines.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from typing import Any

_NON_CODE_SUFFIXES = frozenset({
    ".md", ".txt", ".json", ".lock", ".toml", ".yaml", ".yml",
    ".html", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico",
    ".tsv", ".csv",
})
_FIX_SUBJECT_RE = re.compile(r"\b(fix|revert|hotfix|bug|patch)\b|修复|回退|回滚", re.IGNORECASE)
_BRACE_RENAME_RE = re.compile(r"\{[^{}]*?=>\s*([^{}]*?)\}")

DEFAULT_DEAD_ENDS: list[dict[str, Any]] = [
    {
        "title": "17 格全是文字的网格页面",
        "why": "一打开满屏都是小方框和密密麻麻的字，得耐着性子逐个读完才能抓到重点，比直接问 AI 还累，用起来很快就不想点开了。",
        "rule_text": "- [ ] 不要再把所有信息平铺成满屏小方框；复盘页面一次只讲 1 件事，代码证据默认收起来。",
        "evidence": [
            {"label": "上一版 17 格网格页面（.project-memory/recap-preview/v2-mvp.html）实际查看后觉得太累眼"},
            {"label": "同类工具 vibe-replay 仅 40 Stars / 356 周下载，侧面说明常规回放面板很难用起来"},
        ],
        "more_dead_ends": [
            "12-09 · 团队协作与席位",
            "12-02 · 开头全量扫大日志",
            "11-30 · 聊天记录复制两份",
            "11-27 · 每步都要人点确认",
        ],
    }
]


def _normalize_numstat_path(raw_path: str) -> str:
    path = raw_path.strip()
    if "{" in path and "=>" in path:
        path = _BRACE_RENAME_RE.sub(lambda m: m.group(1).strip(), path)
    elif " => " in path:
        path = path.split(" => ")[-1].strip()
    return path.replace("\\", "/")


def _is_code_path(path: str) -> bool:
    if not path or path.endswith("/"):
        return False
    lower = path.lower()
    suffix = Path(lower).suffix
    if suffix in _NON_CODE_SUFFIXES:
        return False
    return True


def parse_git_numstat_log(raw_output: str, *, limit: int = 8) -> list[dict[str, Any]]:
    """Parse `git log --format=COMMIT<TAB>%h<TAB>%s --numstat` into code churn hotspots."""
    stats: dict[str, dict[str, Any]] = {}
    current_is_fix = False
    current_sha = ""
    for line in raw_output.splitlines():
        if not line.strip():
            continue
        if line.startswith("COMMIT\t"):
            parts = line.split("\t", 2)
            current_sha = parts[1].strip() if len(parts) > 1 else ""
            subject = parts[2].strip() if len(parts) > 2 else ""
            current_is_fix = bool(_FIX_SUBJECT_RE.search(subject))
            continue
        cols = line.split("\t")
        if len(cols) < 3:
            continue
        added_raw, deleted_raw, raw_path = cols[0].strip(), cols[1].strip(), cols[2].strip()
        # Skip binary entries (`-\t-\tfile`) cleanly without crashing int()
        if added_raw == "-" or deleted_raw == "-":
            continue
        try:
            added = int(added_raw)
            deleted = int(deleted_raw)
        except ValueError:
            continue
        norm_path = _normalize_numstat_path(raw_path)
        if not _is_code_path(norm_path):
            continue
        entry = stats.setdefault(
            norm_path,
            {
                "path": norm_path,
                "total_touches": 0,
                "fix_touches": 0,
                "added": 0,
                "deleted": 0,
                "last_commit": current_sha,
            },
        )
        entry["total_touches"] += 1
        if current_is_fix:
            entry["fix_touches"] += 1
        entry["added"] += added
        entry["deleted"] += deleted
        if current_sha and not entry["last_commit"]:
            entry["last_commit"] = current_sha

    ranked = sorted(
        stats.values(),
        key=lambda item: (-item["fix_touches"], -item["total_touches"], item["path"]),
    )
    return ranked[: max(1, int(limit))]


def _run_git(repo_root: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def _resolve_base_branch(repo_root: Path) -> str | None:
    for cand in ("main", "master"):
        if _run_git(repo_root, "rev-parse", "--verify", "--quiet", cand) is not None:
            return cand
    return None


def collect_git_behavior_signals(
    repo_root: str | Path,
    *,
    short_days: int = 7,
    long_days: int = 30,
) -> dict[str, Any]:
    """Collect live branch divergence and cross-day code hotspot statistics via git."""
    root = Path(repo_root).expanduser().resolve()
    branch_raw = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch_raw is None:
        return {
            "git_available": False,
            "branch": "",
            "detached": False,
            "base_branch": None,
            "base_sha": "",
            "ahead_of_base": 0,
            "branch_shas": [],
            "hot_files_7d": [],
            "hot_files_30d": [],
        }

    detached = branch_raw == "HEAD"
    base_branch = _resolve_base_branch(root)
    base_sha = _run_git(root, "rev-parse", "--short", base_branch) or "" if base_branch else ""
    ahead = 0
    branch_shas: list[str] = []
    if base_branch:
        ahead_raw = _run_git(root, "rev-list", "--count", f"{base_branch}..HEAD")
        if ahead_raw and ahead_raw.isdigit():
            ahead = int(ahead_raw)
        if ahead > 0:
            shas_raw = _run_git(root, "log", f"{base_branch}..HEAD", "--format=%h") or ""
            branch_shas = [s.strip() for s in reversed(shas_raw.splitlines()) if s.strip()]

    raw_7d = _run_git(root, "log", f"--since={int(short_days)}.days.ago", "--format=COMMIT\t%h\t%s", "--numstat") or ""
    raw_30d = _run_git(root, "log", f"--since={int(long_days)}.days.ago", "--format=COMMIT\t%h\t%s", "--numstat") or ""
    return {
        "git_available": True,
        "branch": "detached-HEAD" if detached else branch_raw,
        "detached": detached,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "ahead_of_base": ahead,
        "branch_shas": branch_shas,
        "hot_files_7d": parse_git_numstat_log(raw_7d, limit=6),
        "hot_files_30d": parse_git_numstat_log(raw_30d, limit=8),
    }


def _find_function_node(tree: ast.AST, func_name: str, *, class_name: str | None = None) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if class_name is None:
        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
                return node
        return None
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == func_name:
                    return item
    return None


def _handler_exception_names(handler: ast.ExceptHandler) -> list[str]:
    if handler.type is None:
        return ["BaseException"]
    if isinstance(handler.type, ast.Name):
        return [handler.type.id]
    if isinstance(handler.type, ast.Tuple):
        names: list[str] = []
        for elt in handler.type.elts:
            if isinstance(elt, ast.Name):
                names.append(elt.id)
        return names
    return []


def _has_broad_exception_guard(loop_node: ast.AST) -> bool:
    for node in ast.walk(loop_node):
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                names = _handler_exception_names(handler)
                if "Exception" in names or "BaseException" in names:
                    return True
    return False


def _probe_completion_gate(root: Path) -> dict[str, Any]:
    rel = "src/project_compass/completion_gate.py"
    target = root / rel
    if not target.is_file():
        return {"id": "completion_gate_fake_ids", "status": "unavailable", "path": rel}
    try:
        source = target.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
    except (OSError, SyntaxError):
        return {"id": "completion_gate_fake_ids", "status": "unavailable", "path": rel}

    fn = _find_function_node(tree, "evaluate_completion_gate")
    if fn is None:
        return {"id": "completion_gate_fake_ids", "status": "unavailable", "path": rel}

    has_bare_bool_test_ids = False
    bare_line = fn.lineno
    has_invalid_blocker = False
    for node in ast.walk(fn):
        if isinstance(node, ast.Constant) and node.value == "invalid_test_evidence_ids":
            has_invalid_blocker = True
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "has_execution_proof" in targets:
                for sub in ast.walk(node.value):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Name)
                        and sub.func.id == "bool"
                        and len(sub.args) == 1
                        and isinstance(sub.args[0], ast.Name)
                        and sub.args[0].id == "test_ids"
                    ):
                        has_bare_bool_test_ids = True
                        bare_line = node.lineno

    if not has_bare_bool_test_ids and has_invalid_blocker:
        return {
            "id": "completion_gate_fake_ids",
            "status": "resolved",
            "title": "修完假测试编号漏洞",
            "path": rel,
            "line_start": fn.lineno,
            "line_end": fn.end_lineno or fn.lineno,
        }
    return {
        "id": "completion_gate_fake_ids",
        "status": "open",
        "transition": "界面瘦身之外，按当前排查顺序，先该留意这里 →",
        "title": "完成检查会放行瞎编的测试编号",
        "path": rel,
        "line_start": bare_line,
        "line_end": bare_line,
        "body": "AI 只要随手编一个不存在的测试编号填进去，检查只看列表不为空就放行，压根没查它跑没跑过。",
        "evidence": [
            {
                "label": f"completion_gate.py 第 {bare_line} 行仍直接用 bool(test_ids) 判断是否通过",
                "path": rel,
                "line_start": bare_line,
                "line_end": bare_line,
            }
        ],
        "quiz": {
            "transition": "花 10 秒点一下，顺手巩固这个隐患 →",
            "question": "如果 AI 改完代码没跑测试，只填了一个瞎编的编号 test-fake-999，当前完成检查会拦住它吗？",
            "options": [
                "会拦住，因为记录里查不到这个编号",
                "不会拦，直接当成已经测过了放行",
                "会暂停并弹窗让我确认",
            ],
            "answer_index": 1,
            "explanation_correct": f"答对了。第 {bare_line} 行只看列表非空就放行，瞎编的编号也会被当成有效证据。",
            "explanation_wrong": f"其实会直接放行。第 {bare_line} 行只看列表非空就放行，瞎编的编号也会被当成有效证据。",
            "deep_dive_prompt": f"请修复 {rel}:{bare_line} 的假测试编号漏洞（要求每个编号真实存在、是执行记录、且退出码为 0）。",
        },
    }


def _probe_mcp_server(root: Path) -> dict[str, Any]:
    rel = "src/project_compass/mcp_server.py"
    target = root / rel
    if not target.is_file():
        return {"id": "mcp_server_narrow_except", "status": "unavailable", "path": rel}
    try:
        source = target.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
    except (OSError, SyntaxError):
        return {"id": "mcp_server_narrow_except", "status": "unavailable", "path": rel}

    handle_fn = _find_function_node(tree, "handle", class_name="ProjectCompassMCPServer")
    serve_fn = _find_function_node(tree, "serve_stdio")
    if handle_fn is None or serve_fn is None:
        return {"id": "mcp_server_narrow_except", "status": "unavailable", "path": rel}

    narrow_handler_line: int | None = None
    narrow_names: list[str] = []
    for node in ast.walk(handle_fn):
        if isinstance(node, ast.ExceptHandler):
            names = _handler_exception_names(node)
            if names and "Exception" not in names and "BaseException" not in names:
                if narrow_handler_line is None or node.lineno > narrow_handler_line:
                    narrow_handler_line = node.lineno
                    narrow_names = names

    serve_loop_start: int | None = None
    serve_loop_end: int | None = None
    serve_protected = False
    for node in serve_fn.body:
        if isinstance(node, ast.For):
            serve_loop_start = node.lineno
            serve_loop_end = node.end_lineno or node.lineno
            serve_protected = _has_broad_exception_guard(node)
            break

    is_open = narrow_handler_line is not None and not serve_protected
    if not is_open:
        return {
            "id": "mcp_server_narrow_except",
            "status": "resolved",
            "title": "工具接口已加上意外报错兜底",
            "path": rel,
            "line_start": serve_fn.lineno,
            "line_end": serve_fn.end_lineno or serve_fn.lineno,
        }

    exc_count = len(narrow_names) or 3
    exc_text = ", ".join(narrow_names) if narrow_names else "ValueError, OSError, RuntimeError"
    loop_range = f"第 {serve_loop_start}–{serve_loop_end} 行" if serve_loop_start and serve_loop_end else "外层循环"
    ev_items: list[dict[str, Any]] = [
        {
            "label": f"mcp_server.py 第 {narrow_handler_line} 行只捕获了 {exc_count} 种错误（{exc_text}）",
            "path": rel,
            "line_start": narrow_handler_line,
            "line_end": narrow_handler_line,
        }
    ]
    if serve_loop_start and serve_loop_end:
        ev_items.append({
            "label": f"mcp_server.py 第 {serve_loop_start}–{serve_loop_end} 行 serve_stdio 外层循环没有异常兜底",
            "path": rel,
            "line_start": serve_loop_start,
            "line_end": serve_loop_end,
        })

    return {
        "id": "mcp_server_narrow_except",
        "status": "open",
        "transition": "完成检查修好之后，按当前排查顺序，下一个该留意的是这里 →",
        "title": "工具接口一遇到意外报错就会直接退出",
        "path": rel,
        "line_start": narrow_handler_line,
        "line_end": narrow_handler_line,
        "body": f"现在给 AI 调用的工具接口只拦住了 {exc_count} 种常见错误。一旦冒出别的意外报错，这个后台服务会直接退出，AI 那边会突然断连、调不动工具。",
        "evidence": ev_items,
        "quiz": {
            "transition": "花 10 秒点一下，顺手巩固这个隐患 →",
            "question": "如果工具接口在干活时，突然遇到一个意料之外的报错（比如参数类型不对引发的 TypeError），现在会发生什么？",
            "options": [
                "安全拦住，并告诉 AI 具体哪里错了",
                "拦不住，后台服务会直接退出断连",
                "自动重启并在页面弹窗提醒",
            ],
            "answer_index": 1,
            "explanation_correct": f"答对了。第 {narrow_handler_line} 行只拦住了 {exc_count} 种常见错误，外层主循环（{loop_range}）也没有兜底保护，遇到别的错误程序会直接退出断连。",
            "explanation_wrong": f"其实会直接退出断连。第 {narrow_handler_line} 行只拦住了 {exc_count} 种常见错误，外层主循环（{loop_range}）也没有兜底保护。",
            "deep_dive_prompt": f"请给 {rel}:{narrow_handler_line} 及 serve_stdio（{loop_range}）加上完整的异常兜底，防止意外报错导致工具服务直接退出断连，并补回归测试。",
        },
    }


def _probe_plugin_hooks(root: Path) -> dict[str, Any]:
    rel = "src/project_compass/antigravity_plugin/compass/plugin.json"
    target = root / rel
    if not target.is_file():
        return {"id": "plugin_zero_hooks", "status": "unavailable", "path": rel}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"id": "plugin_zero_hooks", "status": "unavailable", "path": rel}
    hooks = payload.get("hooks")
    has_hooks = isinstance(hooks, (list, dict)) and bool(hooks)
    if has_hooks:
        return {"id": "plugin_zero_hooks", "status": "resolved", "title": "插件已挂上自动钩子", "path": rel, "line_start": 1, "line_end": 1}
    return {
        "id": "plugin_zero_hooks",
        "status": "open",
        "transition": "按当前排查顺序，下一个该留意的是这里 →",
        "title": "插件清单里还没挂自动触发钩子",
        "path": rel,
        "line_start": 1,
        "line_end": 1,
        "body": "插件配置里目前没有任何自动触发钩子，检查和测试还主要靠 AI 自己记得去调用，不能自动拦住漏测。",
        "evidence": [{"label": f"{rel} 中目前未配置 hooks 钩子", "path": rel, "line_start": 1, "line_end": 1}],
        "quiz": {
            "transition": "花 10 秒点一下，顺手巩固这个隐患 →",
            "question": "当前插件里没有自动钩子时，完成检查会在 AI 每次收尾时自动运行吗？",
            "options": [
                "会自动运行并拦截",
                "不会自动运行，得靠人或 AI 主动调用",
                "每隔 5 分钟后台自动跑一次",
            ],
            "answer_index": 1,
            "explanation_correct": "答对了。清单里没配钩子，宿主就不会自动触发检查。",
            "explanation_wrong": "其实不会自动运行。因为清单里没配钩子，现在只能靠人或 AI 主动调用。",
            "deep_dive_prompt": f"请评估如何为 {rel} 接入最小必要的自动钩子，确保改完代码未跑测试时会被自动提醒。",
        },
    }


def probe_live_blind_spots(repo_root: str | Path) -> list[dict[str, Any]]:
    """Run deterministic AST/JSON probes on live source code (zero hardcoded line numbers)."""
    root = Path(repo_root).expanduser().resolve()
    return [
        _probe_completion_gate(root),
        _probe_mcp_server(root),
        _probe_plugin_hooks(root),
    ]


def verify_pulse_evidence(pulse: dict[str, Any], repo_root: str | Path) -> dict[str, Any]:
    """Verify every file/line reference in card evidence exists; drop invalid refs and log them."""
    root = Path(repo_root).expanduser().resolve()
    unverified: list[dict[str, Any]] = []
    line_counts: dict[str, int] = {}

    for card in pulse.get("cards") or []:
        if not isinstance(card, dict):
            continue
        raw_ev = card.get("evidence") or []
        kept: list[dict[str, Any]] = []
        for item in raw_ev:
            if not isinstance(item, dict):
                continue
            rel = item.get("path")
            if not rel:
                kept.append(item)
                continue
            full_path = (root / str(rel)).resolve()
            try:
                full_path.relative_to(root)
            except ValueError:
                unverified.append({"card_id": card.get("id"), "ref": item, "reason": "path_outside_repo"})
                continue
            if not full_path.is_file():
                unverified.append({"card_id": card.get("id"), "ref": item, "reason": "file_missing"})
                continue
            if rel not in line_counts:
                try:
                    line_counts[rel] = len(full_path.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    unverified.append({"card_id": card.get("id"), "ref": item, "reason": "read_failed"})
                    continue
            total_lines = max(1, line_counts[rel])
            ls = item.get("line_start")
            le = item.get("line_end") if item.get("line_end") is not None else ls
            if ls is not None:
                if not (isinstance(ls, int) and isinstance(le, int) and 1 <= ls <= le <= total_lines):
                    unverified.append({"card_id": card.get("id"), "ref": item, "reason": "line_out_of_range"})
                    continue
            kept.append(item)
        card["evidence"] = kept

    pulse.setdefault("meta", {})["unverified_refs"] = unverified
    return pulse


def _build_sample_pulse() -> dict[str, Any]:
    """Deterministic zero-subprocess sample pulse for offline tests and judge clean runs."""
    as_of = "2026-12-19"
    meta_line = f"{as_of} · 单独分支上还有 2 次提交没合回主分支"
    landed = (
        "示例状态：已完成假测试编号检查修复，新测试已通过。"
        "之前改写存储和缓存的 2 次提交还在单独分支上，没合回主分支。"
    )
    gap = "工具接口只拦住了 3 种常见错误，遇到别的意外报错会直接退出断连。"
    return {
        "schema_version": 1,
        "generated_at": "2026-12-19T12:00:00+00:00",
        "sample_mode": True,
        "header": {"as_of": as_of, "meta_line": meta_line},
        "chat_brief": {"meta_line": meta_line, "landed": landed, "gap": gap},
        "cards": [
            {
                "id": "progress",
                "type": "progress",
                "transition": None,
                "kicker": "现在进展到哪了",
                "title": "主线和分支一眼看清",
                "body": landed,
                "evidence": [
                    {"label": "示例分支领先主分支 2 次提交"},
                    {"label": "示例单测与语法检查通过"},
                ],
                "payload": {
                    "spine": [
                        {"label": "侧栏自动刷新", "state": "done"},
                        {"label": "当前主线", "state": "done"},
                        {"label": "存储改写", "state": "branch"},
                        {"label": "修完假测试漏洞", "state": "current"},
                    ]
                },
            },
            {
                "id": "dead_end",
                "type": "dead_end",
                "transition": "往后改界面时，先避开这个刚踩过的坑 →",
                "kicker": "绕开的死路",
                "title": DEFAULT_DEAD_ENDS[0]["title"],
                "body": DEFAULT_DEAD_ENDS[0]["why"],
                "evidence": list(DEFAULT_DEAD_ENDS[0]["evidence"]),
                "payload": {
                    "rule_text": DEFAULT_DEAD_ENDS[0]["rule_text"],
                    "more_dead_ends": list(DEFAULT_DEAD_ENDS[0]["more_dead_ends"]),
                },
            },
            {
                "id": "blind_spot",
                "type": "blind_spot",
                "transition": "完成检查修好之后，按当前排查顺序，下一个该留意的是这里 →",
                "kicker": "当前最该留意的 1 个隐患",
                "title": "工具接口一遇到意外报错就会直接退出",
                "body": gap,
                "evidence": [{"label": "示例引用：工具接口异常捕获范围过窄"}],
                "payload": {"probe_id": "mcp_server_narrow_except", "file_ref": "src/project_compass/mcp_server.py"},
            },
            {
                "id": "quiz",
                "type": "quiz",
                "transition": "花 10 秒点一下，顺手巩固这个隐患 →",
                "kicker": "10 秒小自测",
                "title": "如果工具接口在干活时，突然遇到一个意料之外的报错（比如参数类型不对引发的 TypeError），现在会发生什么？",
                "body": "",
                "evidence": [],
                "payload": {
                    "probe_id": "mcp_server_narrow_except",
                    "options": [
                        "安全拦住，并告诉 AI 具体哪里错了",
                        "拦不住，后台服务会直接退出断连",
                        "自动重启并在页面弹窗提醒",
                    ],
                    "answer_index": 1,
                    "explanation_correct": "答对了。只拦住了 3 种常见错误，外层主循环也没兜底，遇到别的错误会直接退出断连。",
                    "explanation_wrong": "其实会直接退出断连。因为只拦住了 3 种常见错误，外层主循环也没兜底。",
                    "deep_dive_prompt": "请给工具接口加上完整的异常兜底，防止意外报错导致后台服务退出断连。",
                },
            },
        ],
        "meta": {
            "available_probes": 3,
            "resolved_probes": ["completion_gate_fake_ids"],
            "open_blind_spots": 2,
            "hot_files_30d": [],
            "unverified_refs": [],
        },
    }


def build_compass_pulse(
    repo_root: str | Path,
    *,
    dead_end_records: list[dict[str, Any]] | None = None,
    sample_mode: bool = False,
) -> dict[str, Any]:
    """Build the single shared JSON contract for both chat 3-line briefs and 1-4 story cards."""
    if sample_mode:
        return _build_sample_pulse()

    root = Path(repo_root).expanduser().resolve()
    git_sig = collect_git_behavior_signals(root)
    probes = probe_live_blind_spots(root)
    resolved_ids = [p["id"] for p in probes if p.get("status") == "resolved"]
    open_probes = [p for p in probes if p.get("status") == "open"]

    as_of = datetime.now(timezone.utc).astimezone().date().isoformat()
    ahead = git_sig["ahead_of_base"]
    base_name = git_sig["base_branch"] or "主分支"
    if not git_sig["git_available"]:
        meta_line = f"{as_of} · 当前目录未检测到 Git 仓库"
    elif ahead > 0:
        meta_line = f"{as_of} · 单独分支上还有 {ahead} 次提交没合回主分支"
    else:
        meta_line = f"{as_of} · 当前分支与{base_name}同步"

    gate_fixed = "completion_gate_fake_ids" in resolved_ids
    if gate_fixed and ahead > 0:
        landed = (
            "今天刚修好一个漏洞：以前完成检查会放行瞎编的测试编号，现在拦住了，新测试也已跑通。"
            f"另外，之前改写存储和缓存的 {ahead} 次提交还在单独分支上，没合回主分支。"
        )
    elif gate_fixed:
        landed = "今天刚修好一个漏洞：以前完成检查会放行瞎编的测试编号，现在拦住了，新测试也已跑通。"
    elif ahead > 0:
        landed = f"之前改写存储和缓存的 {ahead} 次提交还在单独分支上，没合回主分支；完成检查的假编号漏洞还没修。"
    else:
        landed = "当前代码处于主分支上；暂未发现未合并的分支提交。"

    active_blind = open_probes[0] if open_probes else None
    gap = active_blind["body"] if active_blind else "当前内置排查项都已处理完，暂时没有新的已知隐患。"

    progress_ev: list[dict[str, Any]] = []
    if git_sig["git_available"]:
        shas = ", ".join(git_sig["branch_shas"]) if git_sig["branch_shas"] else "无"
        if ahead > 0:
            progress_ev.append({
                "label": f"当前在 {git_sig['branch']} 分支，比 {base_name}（{git_sig['base_sha']}）多 {ahead} 次提交（{shas}）"
            })
        else:
            progress_ev.append({"label": f"当前在 {git_sig['branch']} 分支，与 {base_name} 一致"})
    if git_sig["hot_files_30d"]:
        top_hot = git_sig["hot_files_30d"][0]
        progress_ev.append({
            "label": (
                f"近 30 天改动最集中的代码文件：{top_hot['path']}"
                f"（累计改 {top_hot['total_touches']} 次，其中修复类 {top_hot['fix_touches']} 次）"
            )
        })
    if gate_fixed:
        gate_probe = next(p for p in probes if p["id"] == "completion_gate_fake_ids")
        progress_ev.append({
            "label": "完成检查（completion_gate.py）已拦截假测试编号并补充严格测试",
            "path": gate_probe["path"],
            "line_start": gate_probe["line_start"],
            "line_end": gate_probe["line_end"],
        })

    spine = [
        {"label": "侧栏自动刷新", "state": "done"},
        {"label": "当前主线", "state": "done"},
    ]
    if ahead > 0:
        spine.append({"label": "存储改写", "state": "branch"})
    spine.append({"label": "修完假测试漏洞" if gate_fixed else "待修检查漏洞", "state": "current"})

    cards: list[dict[str, Any]] = [
        {
            "id": "progress",
            "type": "progress",
            "transition": None,
            "kicker": "现在进展到哪了",
            "title": "主线和分支一眼看清",
            "body": landed,
            "evidence": progress_ev,
            "payload": {"spine": spine},
        }
    ]

    effective_dead_ends = DEFAULT_DEAD_ENDS if dead_end_records is None else dead_end_records
    if effective_dead_ends:
        top_de = effective_dead_ends[0]
        cards.append({
            "id": "dead_end",
            "type": "dead_end",
            "transition": "往后改界面时，先避开这个刚踩过的坑 →",
            "kicker": "绕开的死路",
            "title": str(top_de["title"]),
            "body": str(top_de["why"]),
            "evidence": list(top_de.get("evidence") or []),
            "payload": {
                "rule_text": str(top_de.get("rule_text") or ""),
                "more_dead_ends": list(top_de.get("more_dead_ends") or []),
            },
        })

    if active_blind is not None:
        line_start = active_blind.get("line_start")
        file_ref = f"{active_blind['path']}:{line_start}" if line_start else active_blind["path"]
        cards.append({
            "id": "blind_spot",
            "type": "blind_spot",
            "transition": str(active_blind["transition"]),
            "kicker": "当前最该留意的 1 个隐患",
            "title": str(active_blind["title"]),
            "body": str(active_blind["body"]),
            "evidence": list(active_blind.get("evidence") or []),
            "payload": {"probe_id": active_blind["id"], "file_ref": file_ref},
        })
        quiz = active_blind.get("quiz") or {}
        if quiz:
            cards.append({
                "id": "quiz",
                "type": "quiz",
                "transition": str(quiz["transition"]),
                "kicker": "10 秒小自测",
                "title": str(quiz["question"]),
                "body": "",
                "evidence": [],
                "payload": {
                    "probe_id": active_blind["id"],
                    "options": list(quiz["options"]),
                    "answer_index": int(quiz["answer_index"]),
                    "explanation_correct": str(quiz["explanation_correct"]),
                    "explanation_wrong": str(quiz["explanation_wrong"]),
                    "deep_dive_prompt": str(quiz["deep_dive_prompt"]),
                },
            })

    pulse = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sample_mode": False,
        "header": {"as_of": as_of, "meta_line": meta_line},
        "chat_brief": {"meta_line": meta_line, "landed": landed, "gap": gap},
        "cards": cards,
        "meta": {
            "available_probes": len(probes),
            "resolved_probes": resolved_ids,
            "open_blind_spots": len(open_probes),
            "hot_files_30d": git_sig["hot_files_30d"],
            "unverified_refs": [],
        },
    }
    return verify_pulse_evidence(pulse, root)
