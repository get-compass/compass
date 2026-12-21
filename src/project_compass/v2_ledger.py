"""Compass v2 minimal ledger: zero-intrusion global transcript backfill + SQLite FTS5 index.

Pure Python 3.10+ standard library only.
Stores everything outside the target repo under `~/.compass/projects/<sha1>/`
(overridable via `COMPASS_V2_HOME`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
from urllib.parse import quote as url_quote

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_CODEX_SYSTEM_PREFIXES = (
    "# AGENTS.md",
    "<environment_context>",
    "<permissions",
    "<INSTRUCTIONS>",
    "<collaboration_mode>",
    "<turn_aborted>",
    "<skills_instructions>",
)
_IGNORE_WALK_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
    "dist", "build", ".next",
})
_MAX_ENTRY_CHARS = 2000
_AGY_HEAD_SCAN_BYTES = 512 * 1024
# Single-line secret patterns only (never match \r or \n so line pointers stay exact).
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16})\b"
)
_SECRET_BEARER_RE = re.compile(r"(?i)(Bearer[ \t]+)[A-Za-z0-9._-]{20,}")
_SECRET_KV_RE = re.compile(
    r"""(?i)\b(api_key|access_token|secret_key|password|token)\b([ \t]*[:=][ \t]*["']?)[A-Za-z0-9._-]{16,}["']?"""
)


def _redact_secrets(text: str) -> str:
    """Mask common credentials on single lines without consuming newlines or touching source files."""
    out = _SECRET_TOKEN_RE.sub("[REDACTED]", text)
    out = _SECRET_BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", out)
    return out


def compass_home() -> Path:
    override = os.environ.get("COMPASS_V2_HOME", "").strip()
    return Path(override).expanduser().resolve() if override else (Path.home() / ".compass")


def normalize_path_key(path: str | Path) -> str:
    raw = str(Path(path).expanduser().resolve()).replace("\\", "/").rstrip("/")
    return raw.casefold()


def project_id_for(project_path: str | Path) -> str:
    return hashlib.sha1(normalize_path_key(project_path).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def project_store_dir(project_path: str | Path) -> Path:
    return compass_home() / "projects" / project_id_for(project_path)


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _truncate_text(text: str, limit: int = _MAX_ENTRY_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip() + " …[已截断，用 read-ref 看全文]"


def _entry_id(tool: str, session_id: str, line_no: int, role: str, text: str) -> str:
    digest = hashlib.sha1(text[:256].encode("utf-8", errors="replace"), usedforsecurity=False).hexdigest()[:8]
    return f"{tool[:3]}-{session_id[:8]}-L{line_no}-{role[0]}-{digest}"


def _build_agy_match_needles(project_path: Path) -> tuple[list[bytes], list[bytes]]:
    resolved = str(project_path.resolve()).replace("\\", "/").rstrip("/")
    leaf = project_path.resolve().name.strip()
    full_variants: set[bytes] = set()
    for sep in ("/", "\\", "\\\\"):
        v = resolved.replace("/", sep).casefold()
        if v:
            full_variants.add(v.encode("utf-8"))
    if len(resolved) >= 2 and resolved[1] == ":":
        rest_enc = url_quote(resolved[2:], safe="/")
        drive = resolved[0].casefold()
        full_variants.add(f"{drive}%3a{rest_enc}".casefold().encode("utf-8"))
    leaf_variants: set[bytes] = set()
    if leaf:
        leaf_variants.add(leaf.casefold().encode("utf-8"))
        leaf_variants.add(url_quote(leaf, safe="").casefold().encode("utf-8"))
    return sorted(full_variants, key=len, reverse=True), sorted(leaf_variants, key=len, reverse=True)


def _extract_agy_text(obj: dict[str, Any]) -> tuple[str, str] | None:
    src = obj.get("source")
    rtype = obj.get("type")
    content = obj.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    if src == "USER_EXPLICIT" and rtype == "USER_INPUT":
        m = _USER_REQUEST_RE.search(content)
        txt = m.group(1).strip() if m else content.strip()
        if not txt:
            return None
        return "user", txt
    if src == "MODEL" and rtype == "PLANNER_RESPONSE":
        txt = content.strip()
        if not txt:
            return None
        return "assistant", txt
    return None


def _extract_codex_text(obj: dict[str, Any]) -> tuple[str, str] | None:
    if obj.get("type") != "response_item":
        return None
    payload = obj.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "message":
        return None
    role = payload.get("role")
    if role not in ("user", "assistant"):
        return None
    parts: list[str] = []
    for item in payload.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            parts.append(item["text"])
    txt = "\n".join(parts).strip()
    if not txt:
        return None
    if role == "user" and any(txt.startswith(pfx) for pfx in _CODEX_SYSTEM_PREFIXES):
        return None
    return role, txt


def _agy_matches_project(path: Path, full_needles: list[bytes], leaf_needles: list[bytes]) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(_AGY_HEAD_SCAN_BYTES)
    except OSError:
        return False
    if not head:
        return False
    nl = head.find(b"\n")
    first_line = head[:nl] if nl != -1 else head
    if b"call the finish tool with your result" in first_line:
        return False
    if b'"SYSTEM_MESSAGE"' in first_line and b'"USER_EXPLICIT"' not in first_line:
        return False
    if b'"USER_EXPLICIT"' not in head:
        return False
    low = head.lower()
    full_hits = sum(low.count(n) for n in full_needles)
    if full_hits >= 2:
        return True
    leaf_hits = sum(low.count(n) for n in leaf_needles)
    return leaf_hits >= 5


def _codex_matches_project(path: Path, project_key: str) -> tuple[bool, str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
    except OSError:
        return False, ""
    if not first.strip():
        return False, ""
    try:
        obj = json.loads(first)
    except json.JSONDecodeError:
        return False, ""
    payload = obj.get("payload") if isinstance(obj, dict) else None
    if not isinstance(payload, dict):
        return False, ""
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        return False, ""
    cwd_key = cwd.replace("\\", "/").rstrip("/").casefold()
    matched = cwd_key == project_key or cwd_key.startswith(project_key + "/")
    sid = str(payload.get("id") or payload.get("session_id") or path.stem)
    return matched, sid


def _discover_sources(
    project_path: Path,
    *,
    brain_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> list[tuple[str, str, Path]]:
    found: list[tuple[str, str, Path]] = []
    project_key = normalize_path_key(project_path)
    full_needles, leaf_needles = _build_agy_match_needles(project_path)

    agy_root = brain_dir if brain_dir is not None else (Path.home() / ".gemini" / "antigravity" / "brain")
    if agy_root.is_dir():
        for sub in agy_root.iterdir():
            if not sub.is_dir():
                continue
            for rel in (Path(".system_generated") / "logs" / "transcript.jsonl", Path("transcript.jsonl")):
                cand = sub / rel
                if cand.is_file() and _agy_matches_project(cand, full_needles, leaf_needles):
                    found.append(("antigravity", sub.name, cand))
                    break

    cdx_root = codex_dir if codex_dir is not None else (Path.home() / ".codex" / "sessions")
    if cdx_root.is_dir():
        for cand in cdx_root.rglob("*.jsonl"):
            if not cand.is_file():
                continue
            matched, sid = _codex_matches_project(cand, project_key)
            if matched:
                found.append(("codex", sid, cand))

    found.sort(key=lambda item: str(item[2]))
    return found


def _parse_incremental_jsonl(
    tool: str,
    session_id: str,
    path: Path,
    cursor: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    st = path.stat()
    mtime_ns = int(st.st_mtime_ns)
    size = int(st.st_size)

    prev_offset = 0
    prev_line = 0
    if cursor:
        if cursor.get("mtime_ns") == mtime_ns and cursor.get("size") == size:
            return [], cursor
        if int(cursor.get("byte_offset") or 0) <= size:
            prev_offset = int(cursor.get("byte_offset") or 0)
            prev_line = int(cursor.get("line_count") or 0)
        # else: file truncated or rewritten -> reset to 0 and rely on entry id dedupe

    entries: list[dict[str, Any]] = []
    line_no = prev_line
    new_offset = prev_offset
    with path.open("rb") as fh:
        fh.seek(prev_offset)
        while True:
            raw_line = fh.readline()
            if not raw_line:
                break
            # Stop before incomplete trailing line lacking newline
            if not raw_line.endswith(b"\n"):
                break
            new_offset = fh.tell()
            line_no += 1
            text_line = raw_line.decode("utf-8", errors="replace").strip()
            if not text_line:
                continue
            try:
                obj = json.loads(text_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            extracted = _extract_agy_text(obj) if tool == "antigravity" else _extract_codex_text(obj)
            if extracted is None:
                continue
            role, body = extracted
            ts = str(obj.get("created_at") or obj.get("timestamp") or "")
            step_idx = obj.get("step_index", line_no)
            eid = _entry_id(tool, session_id, line_no, role, body)
            entries.append({
                "id": eid,
                "session_id": session_id,
                "tool": tool,
                "role": role,
                "ts": ts,
                "step_index": step_idx,
                "text": _redact_secrets(_truncate_text(body)),
                "source_ref": f"{path}#L{line_no}",
            })

    next_cursor = {
        "tool": tool,
        "session_id": session_id,
        "mtime_ns": mtime_ns,
        "size": size,
        "byte_offset": new_offset,
        "line_count": line_no,
    }
    return entries, next_cursor


def _connect_index(db_path: Path) -> tuple[sqlite3.Connection, bool]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entries (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            tool TEXT NOT NULL,
            role TEXT NOT NULL,
            ts TEXT NOT NULL,
            step_index INTEGER,
            text TEXT NOT NULL,
            source_ref TEXT NOT NULL
        )
        """
    )
    has_trigram = True
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts
            USING fts5(id UNINDEXED, text, tokenize='trigram')
            """
        )
    except sqlite3.OperationalError:
        has_trigram = False
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts
            USING fts5(id UNINDEXED, text)
            """
        )
    return conn, has_trigram


def _insert_entries_to_db(conn: sqlite3.Connection, entries: list[dict[str, Any]]) -> int:
    inserted = 0
    for item in entries:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO entries (id, session_id, tool, role, ts, step_index, text, source_ref)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["id"],
                item["session_id"],
                item["tool"],
                item["role"],
                item["ts"],
                item.get("step_index") if isinstance(item.get("step_index"), int) else None,
                item["text"],
                item["source_ref"],
            ),
        )
        if cur.rowcount == 1:
            inserted += 1
            conn.execute("INSERT INTO entries_fts (id, text) VALUES (?, ?)", (item["id"], item["text"]))
    conn.commit()
    return inserted


def rebuild_index(store_dir: Path) -> int:
    """Drop and rebuild index.sqlite entirely from ledger.jsonl."""
    db_path = store_dir / "index.sqlite"
    ledger_path = store_dir / "ledger.jsonl"
    if db_path.exists():
        db_path.unlink()
    conn, _ = _connect_index(db_path)
    try:
        if not ledger_path.is_file():
            return 0
        rows: list[dict[str, Any]] = []
        with ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("id"):
                    rows.append(obj)
        return _insert_entries_to_db(conn, rows)
    finally:
        conn.close()


def _run_git_utf8(repo_root: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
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
    return res.stdout if res.returncode == 0 else None


def _collect_workspace_snapshot(project_path: Path) -> dict[str, Any]:
    is_git = (project_path / ".git").exists()
    if is_git:
        branch = (_run_git_utf8(project_path, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
        log_raw = _run_git_utf8(project_path, "log", "-n", "8", "--format=%h %ad %s", "--date=short") or ""
        recent_commits = [ln.strip() for ln in log_raw.splitlines() if ln.strip()]
        status_raw = _run_git_utf8(project_path, "status", "--porcelain") or ""
        dirty_files: list[str] = []
        dir_counts: dict[str, int] = {}
        for ln in status_raw.splitlines():
            if len(ln) < 4:
                continue
            rel = ln[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel.startswith('"') and rel.endswith('"'):
                rel = rel[1:-1]
            rel_norm = rel.replace("\\", "/")
            dirty_files.append(rel_norm)
            top = rel_norm.split("/", 1)[0] if "/" in rel_norm else "(根目录)"
            dir_counts[top] = dir_counts.get(top, 0) + 1

        recent_modified: list[dict[str, Any]] = []
        for rel in dirty_files:
            fp = project_path / rel
            if fp.is_file():
                try:
                    st = fp.stat()
                    recent_modified.append({
                        "path": rel,
                        "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M"),
                        "mtime_ts": st.st_mtime,
                    })
                except OSError:
                    continue
        recent_modified.sort(key=lambda x: x["mtime_ts"], reverse=True)
        for item in recent_modified:
            item.pop("mtime_ts", None)
        top_dirs = sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        return {
            "is_git": True,
            "branch": branch,
            "dirty_count": len(dirty_files),
            "dirty_dirs": [{"dir": k, "count": v} for k, v in top_dirs],
            "recent_modified": recent_modified[:20],
            "recent_commits": recent_commits,
        }

    # Non-git fallback: walk files and sort by mtime
    recent_modified_all: list[tuple[float, str]] = []
    for root, dirs, files in os.walk(project_path):
        dirs[:] = [d for d in dirs if d not in _IGNORE_WALK_DIRS]
        for fname in files:
            fp = Path(root) / fname
            try:
                st = fp.stat()
                rel = fp.relative_to(project_path).as_posix()
                recent_modified_all.append((st.st_mtime, rel))
            except OSError:
                continue
    recent_modified_all.sort(reverse=True)
    return {
        "is_git": False,
        "branch": "",
        "dirty_count": 0,
        "dirty_dirs": [],
        "recent_modified": [
            {
                "path": rel,
                "mtime": datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M"),
            }
            for ts, rel in recent_modified_all[:20]
        ],
        "recent_commits": [],
    }


def sync_project(
    project_path: str | Path,
    *,
    brain_dir: str | Path | None = None,
    codex_dir: str | Path | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    proj = Path(project_path).expanduser().resolve()
    store_dir = project_store_dir(proj)
    store_dir.mkdir(parents=True, exist_ok=True)
    meta_path = store_dir / "meta.json"
    ledger_path = store_dir / "ledger.jsonl"
    db_path = store_dir / "index.sqlite"

    meta = _load_json(meta_path, {"project_path": str(proj), "project_name": proj.name, "cursors": {}})
    cursors: dict[str, Any] = dict(meta.get("cursors") or {})
    sources = _discover_sources(
        proj,
        brain_dir=Path(brain_dir).expanduser().resolve() if brain_dir else None,
        codex_dir=Path(codex_dir).expanduser().resolve() if codex_dir else None,
    )

    if not db_path.is_file() and ledger_path.is_file():
        rebuild_index(store_dir)

    conn, _ = _connect_index(db_path)
    new_rows: list[dict[str, Any]] = []
    agy_sessions = 0
    codex_sessions = 0
    try:
        for tool, sid, src_path in sources:
            if tool == "antigravity":
                agy_sessions += 1
            else:
                codex_sessions += 1
            key = str(src_path)
            entries, next_cursor = _parse_incremental_jsonl(tool, sid, src_path, cursors.get(key))
            cursors[key] = next_cursor
            if entries:
                new_rows.extend(entries)

        inserted = 0
        if new_rows:
            existing_ids = {row[0] for row in conn.execute("SELECT id FROM entries").fetchall()}
            truly_new = [r for r in new_rows if r["id"] not in existing_ids]
            if truly_new:
                with ledger_path.open("a", encoding="utf-8") as fh:
                    for item in truly_new:
                        fh.write(json.dumps(item, ensure_ascii=False) + "\n")
                inserted = _insert_entries_to_db(conn, truly_new)

        total_entries = int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
    finally:
        conn.close()

    workspace_snap = _collect_workspace_snapshot(proj)
    meta.update({
        "project_path": str(proj),
        "project_name": proj.name,
        "last_synced_at": datetime.now(timezone.utc).astimezone().isoformat(),
        "cursors": cursors,
        "workspace": workspace_snap,
    })
    _save_json_atomic(meta_path, meta)
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    return {
        "project_path": str(proj),
        "store_dir": str(store_dir),
        "agy_sessions": agy_sessions,
        "codex_sessions": codex_sessions,
        "new_entries": inserted,
        "total_entries": total_entries,
        "dirty_count": workspace_snap["dirty_count"],
        "dirty_dirs": workspace_snap["dirty_dirs"],
        "elapsed_ms": elapsed_ms,
    }


def _matches_ignored(session_id: str, ignored: list[str]) -> bool:
    sid_low = session_id.casefold()
    return any(sid_low == pat.casefold() or sid_low.startswith(pat.casefold()) for pat in ignored if pat)


def ignore_session(project_path: str | Path, session_ref: str) -> dict[str, Any]:
    """Hide a noisy/off-topic session from `brief` output while keeping raw logs untouched."""
    target = session_ref.strip()
    if len(target) < 4:
        raise ValueError("请提供至少 4 位会话 ID 或前缀")
    proj = Path(project_path).expanduser().resolve()
    store_dir = project_store_dir(proj)
    meta_path = store_dir / "meta.json"
    meta = _load_json(meta_path, {"project_path": str(proj), "project_name": proj.name, "cursors": {}})
    ignored: list[str] = [str(x).strip() for x in (meta.get("ignored_sessions") or []) if str(x).strip()]

    # Expand unique prefix to full session_id when present in known cursors
    known_sids = sorted({
        str(c.get("session_id") or "").strip()
        for c in (meta.get("cursors") or {}).values()
        if isinstance(c, dict) and c.get("session_id")
    })
    matches = [sid for sid in known_sids if sid.casefold() == target.casefold() or sid.casefold().startswith(target.casefold())]
    canonical = matches[0] if len(matches) == 1 else target
    if not any(x.casefold() == canonical.casefold() for x in ignored):
        ignored.append(canonical)
    meta["ignored_sessions"] = ignored
    _save_json_atomic(meta_path, meta)
    return {"project_path": str(proj), "ignored": canonical, "ignored_count": len(ignored), "ignored_sessions": ignored}


def unignore_session(project_path: str | Path, session_ref: str) -> dict[str, Any]:
    """Restore a previously hidden session in `brief` output."""
    target = session_ref.strip().casefold()
    proj = Path(project_path).expanduser().resolve()
    store_dir = project_store_dir(proj)
    meta_path = store_dir / "meta.json"
    meta = _load_json(meta_path, {"project_path": str(proj), "project_name": proj.name, "cursors": {}})
    prev: list[str] = [str(x).strip() for x in (meta.get("ignored_sessions") or []) if str(x).strip()]
    kept = [x for x in prev if not (x.casefold() == target or x.casefold().startswith(target))]
    meta["ignored_sessions"] = kept
    _save_json_atomic(meta_path, meta)
    return {"project_path": str(proj), "removed": len(prev) - len(kept), "ignored_count": len(kept), "ignored_sessions": kept}


def build_brief(
    project_path: str | Path,
    *,
    days: int = 7,
    max_sessions: int = 12,
) -> dict[str, Any]:
    proj = Path(project_path).expanduser().resolve()
    store_dir = project_store_dir(proj)
    meta = _load_json(store_dir / "meta.json", {})
    ignored: list[str] = [str(x).strip() for x in (meta.get("ignored_sessions") or []) if str(x).strip()]
    db_path = store_dir / "index.sqlite"
    if not db_path.is_file() and (store_dir / "ledger.jsonl").is_file():
        rebuild_index(store_dir)
    if not db_path.is_file():
        return {
            "project_path": str(proj),
            "sessions": [],
            "ignored_count": 0,
            "ignored_sessions": ignored,
            "workspace": meta.get("workspace") or {},
            "note": "尚未同步，请先运行 sync",
        }

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
    conn, _ = _connect_index(db_path)
    try:
        rows = conn.execute(
            "SELECT session_id, tool, role, ts, text, source_ref FROM entries ORDER BY ts ASC, rowid ASC"
        ).fetchall()
    finally:
        conn.close()

    by_session: dict[tuple[str, str], list[tuple[str, str, str, str]]] = {}
    for sid, tool, role, ts, text, ref in rows:
        by_session.setdefault((tool, sid), []).append((role, ts, text, ref))

    summaries: list[dict[str, Any]] = []
    hidden_ids: list[str] = []
    for (tool, sid), items in by_session.items():
        first_ts = next((x[1] for x in items if x[1]), "")
        last_ts = next((x[1] for x in reversed(items) if x[1]), "")
        if last_ts and last_ts < cutoff:
            continue
        if ignored and _matches_ignored(sid, ignored):
            hidden_ids.append(sid)
            continue
        users = [x for x in items if x[0] == "user"]
        assts = [x for x in items if x[0] == "assistant"]
        summaries.append({
            "tool": tool,
            "session_id": sid,
            "first_ts": first_ts,
            "last_ts": last_ts,
            "user_turns": len(users),
            "assistant_turns": len(assts),
            "first_user": {"text": users[0][2][:260], "source_ref": users[0][3]} if users else None,
            "recent_users": [{"text": u[2][:260], "source_ref": u[3]} for u in users[-2:]],
            "latest_assistant": {"text": assts[-1][2][:360], "source_ref": assts[-1][3]} if assts else None,
        })

    summaries.sort(key=lambda s: s["last_ts"], reverse=True)
    return {
        "project_path": str(proj),
        "store_dir": str(store_dir),
        "days": days,
        "total_active_sessions": len(summaries),
        "ignored_count": len(hidden_ids),
        "ignored_sessions": hidden_ids,
        "sessions": summaries[: max(1, int(max_sessions))],
        "workspace": meta.get("workspace") or {},
    }


def search_entries(project_path: str | Path, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
    proj = Path(project_path).expanduser().resolve()
    store_dir = project_store_dir(proj)
    db_path = store_dir / "index.sqlite"
    if not db_path.is_file() and (store_dir / "ledger.jsonl").is_file():
        rebuild_index(store_dir)
    if not db_path.is_file():
        return []
    q = query.strip()
    if not q:
        return []
    cap = max(1, int(limit))
    conn, has_trigram = _connect_index(db_path)
    try:
        rows: list[tuple[Any, ...]] = []
        if has_trigram and len(q) >= 3:
            escaped = '"' + q.replace('"', '""') + '"'
            try:
                rows = conn.execute(
                    """
                    SELECT e.session_id, e.tool, e.role, e.ts, e.text, e.source_ref
                    FROM entries_fts f
                    JOIN entries e ON e.id = f.id
                    WHERE entries_fts MATCH ?
                    ORDER BY e.ts DESC
                    LIMIT ?
                    """,
                    (escaped, cap),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            rows = conn.execute(
                """
                SELECT session_id, tool, role, ts, text, source_ref
                FROM entries
                WHERE text LIKE ?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (f"%{q}%", cap),
            ).fetchall()
    finally:
        conn.close()

    return [
        {
            "session_id": sid,
            "tool": tool,
            "role": role,
            "ts": ts,
            "text": text[:360],
            "source_ref": ref,
        }
        for sid, tool, role, ts, text, ref in rows
    ]


def read_source_ref(source_ref: str) -> dict[str, Any]:
    if "#L" not in source_ref:
        raise ValueError(f"source_ref 必须形如 <path>#L<line>：{source_ref}")
    raw_path, raw_line = source_ref.rsplit("#L", 1)
    line_no = int(raw_line)
    fp = Path(raw_path)
    if not fp.is_file():
        raise FileNotFoundError(f"找不到原始日志：{fp}")
    target_line = ""
    with fp.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, ln in enumerate(fh, 1):
            if idx == line_no:
                target_line = ln
                break
    if not target_line:
        raise IndexError(f"行号超出范围：{source_ref}")
    obj = json.loads(target_line)
    extracted = _extract_agy_text(obj) or _extract_codex_text(obj)
    if extracted is not None:
        role, body = extracted
    else:
        role = str(obj.get("source") or obj.get("type") or "raw")
        body = json.dumps(obj, ensure_ascii=False)
    return {
        "source_ref": source_ref,
        "role": role,
        "ts": str(obj.get("created_at") or obj.get("timestamp") or ""),
        "text": _redact_secrets(body),
    }


def _format_brief_text(brief: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# Compass v2 底稿简报 · {Path(brief['project_path']).name}",
        f"近 {brief.get('days', 7)} 天活跃会话：{brief.get('total_active_sessions', 0)} 个（展示最新 {len(brief.get('sessions', []))} 个）",
    ]
    ws = brief.get("workspace") or {}
    if ws.get("is_git"):
        dirs = "、".join(f"{d['dir']}({d['count']})" for d in (ws.get("dirty_dirs") or [])[:6])
        lines.append(f"分支：{ws.get('branch') or '未知'} · 未提交改动：{ws.get('dirty_count', 0)} 项（{dirs or '无'}）")
        if ws.get("recent_commits"):
            lines.append("最近提交：" + " | ".join(ws["recent_commits"][:3]))
    elif ws.get("recent_modified"):
        lines.append("非 Git 目录，按文件修改时间列出最近变动。")

    if ws.get("recent_modified"):
        lines.append("最近修改文件（前 8）：" + "、".join(f"{x['path']}({x['mtime']})" for x in ws["recent_modified"][:8]))

    lines.append("")
    for s in brief.get("sessions") or []:
        lines.append(f"## [{s['tool']}] {s['session_id']} ({s['first_ts'][:16]} ~ {s['last_ts'][:16]} · 人{s['user_turns']}/AI{s['assistant_turns']})")
        if s.get("first_user"):
            lines.append(f"- 开局诉求：{s['first_user']['text']}  [{s['first_user']['source_ref']}]")
        for u in (s.get("recent_users") or []):
            if s.get("first_user") and u["source_ref"] == s["first_user"]["source_ref"]:
                continue
            lines.append(f"- 近期诉求：{u['text']}  [{u['source_ref']}]")
        if s.get("latest_assistant"):
            lines.append(f"- 最新回复：{s['latest_assistant']['text']}  [{s['latest_assistant']['source_ref']}]")
        lines.append("")
    ignored_count = int(brief.get("ignored_count") or 0)
    if ignored_count > 0:
        short_ids = "、".join(str(x)[:8] for x in (brief.get("ignored_sessions") or []))
        lines.append(
            f"注：已隐藏 {ignored_count} 个杂项会话（{short_ids}），"
            f'如需恢复可运行 python -m project_compass.v2_ledger unignore "{brief["project_path"]}" <会话ID>。'
        )
    return "\n".join(lines).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compass v2 minimal ledger CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Incrementally sync AGY/Codex transcripts and workspace snapshot")
    p_sync.add_argument("project_path")
    p_sync.add_argument("--brain-dir", default=None)
    p_sync.add_argument("--codex-dir", default=None)

    p_brief = sub.add_parser("brief", help="Output cross-session brief for review")
    p_brief.add_argument("project_path")
    p_brief.add_argument("--days", type=int, default=7)
    p_brief.add_argument("--max-sessions", type=int, default=12)
    p_brief.add_argument("--json", action="store_true")

    p_search = sub.add_parser("search", help="Search ledger via SQLite FTS5 trigram / LIKE")
    p_search.add_argument("project_path")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=10)

    p_ref = sub.add_parser("read-ref", help="Read full untruncated record at <path>#L<line>")
    p_ref.add_argument("source_ref")

    p_ign = sub.add_parser("ignore", help="Hide an off-topic session from brief output")
    p_ign.add_argument("project_path")
    p_ign.add_argument("session_id")

    p_unign = sub.add_parser("unignore", help="Restore a previously hidden session")
    p_unign.add_argument("project_path")
    p_unign.add_argument("session_id")

    args = parser.parse_args(argv)
    if args.cmd == "sync":
        out = sync_project(args.project_path, brain_dir=args.brain_dir, codex_dir=args.codex_dir)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "brief":
        out = build_brief(args.project_path, days=args.days, max_sessions=args.max_sessions)
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else _format_brief_text(out))
        return 0
    if args.cmd == "search":
        print(json.dumps(search_entries(args.project_path, args.query, limit=args.limit), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "read-ref":
        print(json.dumps(read_source_ref(args.source_ref), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "ignore":
        print(json.dumps(ignore_session(args.project_path, args.session_id), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "unignore":
        print(json.dumps(unignore_session(args.project_path, args.session_id), ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
