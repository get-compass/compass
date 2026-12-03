from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse
from collections.abc import Callable
import inspect
from datetime import datetime, timezone
from threading import Event, RLock, Thread, Timer
import webbrowser

from .agent_http import OwnerBrowserAccess, RequestTooLarge, route_agent_request
from .evidence_filters import atomic_write_bytes, is_public_raw_event, path_lock, resolve_member_id
from .host_adapter import parse_workspace_uri
from .models import EvidenceEvent, EvidenceRelation
from .project_workspace import ProjectWorkspace
from .team_templates import extract_priority_dispatches, list_team_templates, record_priority_dispatch

if TYPE_CHECKING:
    from .agent_hints import AsyncHintCache
    from .derived_context import DerivedContext


STATIC_ROOT = Path(__file__).parent / "web"
STATIC_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/logo.svg": ("logo.svg", "image/svg+xml; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml; charset=utf-8"),
}

ReviewCallback = Callable[..., dict]


def _async_llm_hints_enabled() -> bool:
    """Default-off polling LLM hints; opt in only via COMPASS_ENABLE_ASYNC_LLM_HINTS=1."""
    return str(os.environ.get("COMPASS_ENABLE_ASYNC_LLM_HINTS", "")).strip().lower() in {
        "1",
        "true",
        "yes",
    }


class InvestigationStateChanged(RuntimeError):
    pass


DASHBOARD_CACHE_VERSION = 2
_DASHBOARD_CACHE_FILENAME = "dashboard-state-cache.json"
_MAX_UNREFERENCED_NON_TOOL_CATALOG = 400
_MAX_UNREFERENCED_TOOL_CATALOG = 150
_WIRE_EVIDENCE_COMPACT_THRESHOLD = 600


def _collect_fact_evidence_ids(facts: list[dict], sink: set[str]) -> None:
    for fact in facts or ():
        if not isinstance(fact, dict):
            continue
        for eid in fact.get("evidence_ids") or ():
            if eid:
                sink.add(str(eid))
        source_state = fact.get("source_state")
        if isinstance(source_state, dict):
            for key in ("replacement_ids", "observation_ids"):
                for eid in source_state.get(key) or ():
                    if eid:
                        sink.add(str(eid))


def _compact_http_dashboard_state(payload: dict) -> dict:
    """Trim unlinked historical tool noise on the HTTP wire while keeping counts and citations intact."""
    evidence = payload.get("evidence")
    if not isinstance(evidence, list) or len(evidence) <= _WIRE_EVIDENCE_COMPACT_THRESHOLD:
        return payload

    referenced_ids: set[str] = set()
    team = payload.get("team")
    if isinstance(team, dict):
        _collect_fact_evidence_ids(team.get("facts") or [], referenced_ids)
    personal = payload.get("personal")
    if isinstance(personal, dict):
        for view in personal.values():
            if isinstance(view, dict):
                _collect_fact_evidence_ids(view.get("facts") or [], referenced_ids)
    for rel_key in ("candidate_relations", "confirmed_relations"):
        for rel in payload.get(rel_key) or ():
            if isinstance(rel, dict) and rel.get("evidence_id"):
                referenced_ids.add(str(rel["evidence_id"]))
    for req in payload.get("evidence_requests") or ():
        if not isinstance(req, dict):
            continue
        for key in ("requested_evidence_ids", "new_evidence_ids"):
            for eid in req.get(key) or ():
                if eid:
                    referenced_ids.add(str(eid))
    for item in payload.get("activity_stream") or ():
        if not isinstance(item, dict):
            continue
        if item.get("primary_evidence_id"):
            referenced_ids.add(str(item["primary_evidence_id"]))
        for eid in item.get("evidence_ids") or ():
            if eid:
                referenced_ids.add(str(eid))
    for item in payload.get("personal_activity") or ():
        if isinstance(item, dict) and item.get("last_event_id"):
            referenced_ids.add(str(item["last_event_id"]))

    kept_indices: set[int] = set()
    unlinked_non_tool: list[int] = []
    unlinked_tools: list[int] = []
    tool_kinds = {"tool_call", "tool_result"}
    for idx, entry in enumerate(evidence):
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("id") or "")
        if eid and eid in referenced_ids:
            kept_indices.add(idx)
        elif entry.get("kind") in tool_kinds:
            unlinked_tools.append(idx)
        else:
            unlinked_non_tool.append(idx)

    if unlinked_non_tool:
        kept_indices.update(unlinked_non_tool[-_MAX_UNREFERENCED_NON_TOOL_CATALOG:])
    if unlinked_tools:
        kept_indices.update(unlinked_tools[-_MAX_UNREFERENCED_TOOL_CATALOG:])

    kept_evidence = [evidence[idx] for idx in sorted(kept_indices)]
    kept_ids = {str(entry.get("id") or "") for entry in kept_evidence if isinstance(entry, dict) and entry.get("id")}

    compact = dict(payload)
    if isinstance(team, dict):
        team_copy = dict(team)
        if isinstance(team_copy.get("evidence_ids"), list):
            team_copy["evidence_ids"] = [eid for eid in team_copy["evidence_ids"] if eid in kept_ids]
        compact["team"] = team_copy
    if isinstance(personal, dict):
        personal_copy = dict(personal)
        for member_key, view in personal.items():
            if isinstance(view, dict) and isinstance(view.get("evidence_ids"), list):
                view_copy = dict(view)
                view_copy["evidence_ids"] = [eid for eid in view_copy["evidence_ids"] if eid in kept_ids]
                personal_copy[member_key] = view_copy
        compact["personal"] = personal_copy
    compact["evidence"] = kept_evidence
    compact["evidence_catalog_trimmed"] = True
    compact["evidence_catalog_total"] = len(evidence)
    return compact


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _workspace_state_stat_sig(project_dir: Path) -> tuple[int, int, int, int, int, int] | None:
    state_sig = _stat_sig(project_dir / "state.json")
    if state_sig is None:
        return None
    wal_sig = _stat_sig(project_dir / "events.wal.jsonl") or (0, 0)
    cold_sig = _stat_sig(project_dir / "events.cold.tools.jsonl") or (0, 0)
    return (state_sig[0], state_sig[1], wal_sig[0], wal_sig[1], cold_sig[0], cold_sig[1])


def _code_index_stat_signature(ws) -> tuple[int, int] | None:
    if ws is None:
        return None
    return _stat_sig(ws.state_path.parent / "code-index.json")


def _normalize_dashboard_cache_payload(payload: dict) -> dict:
    normalized = dict(payload)
    normalized["intake"] = {
        "enabled": True,
        "channel": "antigravity",
        "syncing": True,
        "updated": False,
        "refreshable": False,
    }
    normalized["state_version"] = 0
    normalized["sample_mode"] = False
    return normalized


def _encode_dashboard_cache_payload_bytes(payload: dict) -> bytes:
    normalized = _normalize_dashboard_cache_payload(payload)
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def load_dashboard_state_cache_from_paths(ws_root: Path, project_path: Path) -> bytes | None:
    """Fast stdlib-only 2-line NDJSON cache check; parses only line 1 header and returns raw payload bytes."""
    try:
        resolved_project = Path(project_path).expanduser().resolve()
        project_id = hashlib.sha1(str(resolved_project).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
        project_dir = Path(ws_root).expanduser().resolve() / "projects" / project_id
        state_sig = _workspace_state_stat_sig(project_dir)
        if state_sig is None:
            return None
        cache_path = project_dir / _DASHBOARD_CACHE_FILENAME
        if not cache_path.is_file():
            return None
        code_sig = _stat_sig(project_dir / "code-index.json")
        with path_lock(cache_path):
            raw_bytes = cache_path.read_bytes()
        header_bytes, sep, payload_bytes = raw_bytes.partition(b"\n")
        if not sep or not payload_bytes:
            return None
        header = json.loads(header_bytes.decode("utf-8"))
        if not isinstance(header, dict):
            return None
        if header.get("cache_version") != DASHBOARD_CACHE_VERSION or header.get("project_id") != project_id:
            return None
        if header.get("state_sig") != list(state_sig):
            return None
        expected_code_sig = list(code_sig) if code_sig is not None else None
        if header.get("code_index_sig") != expected_code_sig:
            return None
        payload_bytes = payload_bytes.rstrip(b"\r\n")
        if not (payload_bytes.startswith(b"{") and payload_bytes.endswith(b"}")):
            return None
        return payload_bytes
    except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
        return None


def load_dashboard_state_cache(ws) -> dict | None:
    """Return persisted compact dashboard snapshot dict when state.json and code-index.json stats match."""
    if ws is None:
        return None
    raw_bytes = load_dashboard_state_cache_from_paths(ws.workspace_root, ws.project_path)
    if raw_bytes is None:
        return None
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("evidence"), list):
        return None
    return payload


def _write_dashboard_state_cache(
    cache_path: Path,
    project_id: str,
    state_sig: tuple[int, int],
    code_sig: tuple[int, int] | None,
    wire_bytes: bytes,
    *,
    seq: int | None = None,
    seq_getter: Callable[[], int] | None = None,
    on_written: Callable[[], None] | None = None,
) -> bool:
    try:
        header_bytes = json.dumps(
            {
                "cache_version": DASHBOARD_CACHE_VERSION,
                "project_id": project_id,
                "state_sig": list(state_sig),
                "code_index_sig": list(code_sig) if code_sig is not None else None,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        ndjson_bytes = header_bytes + b"\n" + wire_bytes
        with path_lock(cache_path):
            if seq is not None and seq_getter is not None and seq != seq_getter():
                return False
            atomic_write_bytes(cache_path, ndjson_bytes)
        if on_written is not None:
            on_written()
        return True
    except (OSError, TypeError, ValueError):
        return False


def save_dashboard_state_cache_async(
    ws,
    state_sig: tuple[int, int],
    code_sig: tuple[int, int] | None,
    payload: dict | None = None,
    *,
    wire_bytes: bytes | None = None,
    seq: int | None = None,
    seq_getter: Callable[[], int] | None = None,
    on_written: Callable[[], None] | None = None,
) -> Thread | None:
    if ws is None or state_sig is None:
        return None
    if wire_bytes is None:
        if payload is None:
            return None
        wire_bytes = _encode_dashboard_cache_payload_bytes(_compact_http_dashboard_state(payload))
    cache_path = ws.state_path.parent / _DASHBOARD_CACHE_FILENAME
    thread = Thread(
        target=_write_dashboard_state_cache,
        args=(cache_path, ws.project_id, state_sig, code_sig, wire_bytes),
        kwargs={"seq": seq, "seq_getter": seq_getter, "on_written": on_written},
        daemon=True,
    )
    thread.start()
    return thread


def _parse_since_version(query_str: str) -> int | None:
    raw = parse_qs(query_str).get("since_version", [""])[0].strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


class _DashboardHandler(BaseHTTPRequestHandler):
    server: "DashboardHTTPServer"
    timeout = 10

    def log_message(self, *_args) -> None:
        return

    def _send(self, status: int, body: str | bytes, content_type: str, headers=None) -> None:
        raw = bytes(body) if isinstance(body, (bytes, bytearray)) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")

    def _reject(self, status, payload):
        # Closing with unread request bytes can reset the connection on Windows,
        # hiding an otherwise valid401/403 response from the submitting client.
        if self.command == 'POST':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                # Discard modest over-limit bodies without parsing them. Keep a
                # separate1MiB/1s drain ceiling for untrusted oversized requests.
                if 0 < length <= 1024 * 1024:
                    self.connection.settimeout(1)
                    self.rfile.read(length)
            except (OSError, ValueError):
                pass
        self.close_connection = True
        self._json(status, payload)

    def _request_json(self) -> dict:
        if self.headers.get('Transfer-Encoding'):
            raise ValueError('chunked requests are unsupported')
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0:
            raise ValueError('invalid request length')
        if length > 256 * 1024:
            raise RequestTooLarge('request exceeds bound')
        self.connection.settimeout(5)
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("request body must be an object")
        return value

    def _read_json_or_reject(self, *, optional: bool = False) -> dict | None:
        try:
            if optional and not int(self.headers.get("Content-Length", "0")) and not self.headers.get("Transfer-Encoding"):
                return {}
            return self._request_json()
        except RequestTooLarge:
            self._reject(413, {"error": "request exceeds bound"})
            return None
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return None

    def _require_local_post_guard(
        self,
        *,
        require_json_content_type: bool = False,
    ) -> tuple[bool, tuple[int, dict] | None]:
        """Enforce loopback Host, Origin/Sec-Fetch-Site (or trusted sidecar secret), and safe Content-Type."""
        local_hosts = {"127.0.0.1", "localhost", "::1"}
        host_header = str(self.headers.get("Host") or "").strip()
        req_ver = getattr(self, "request_version", None)
        if not host_header:
            if req_ver and req_ver != "HTTP/1.0":
                return False, (403, {"error": "local loopback host required"})
        else:
            try:
                host_only = urlparse(f"http://{host_header}").hostname or ""
            except ValueError:
                return False, (403, {"error": "local loopback host required"})
            if host_only.lower() not in local_hosts:
                return False, (403, {"error": "local loopback host required"})

        secret = getattr(self.server, "sidecar_internal_secret", None)
        provided_secret = str(self.headers.get("X-Compass-Sidecar-Secret") or "")
        client_addr = getattr(self, "client_address", None)
        client_ip = str((client_addr or ("", 0))[0] or "")
        trusted_sidecar_proxy = bool(
            secret
            and provided_secret
            and provided_secret.isascii()
            and client_ip in {"127.0.0.1", "::1"}
            and hmac.compare_digest(provided_secret, secret)
        )

        origin_header = str(self.headers.get("Origin") or "").strip()
        sec_fetch_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if not trusted_sidecar_proxy:
            if sec_fetch_site == "cross-site":
                return False, (403, {"error": "cross-origin mutation blocked"})
            if origin_header:
                try:
                    origin_host = urlparse(origin_header).hostname or ""
                except ValueError:
                    return False, (403, {"error": "cross-origin mutation blocked"})
                if origin_host.lower() not in local_hosts:
                    return False, (403, {"error": "cross-origin mutation blocked"})

        content_type = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type in {"text/plain", "multipart/form-data"}:
            return False, (415, {"error": "Content-Type must be application/json"})
        if content_type == "application/x-www-form-urlencoded":
            if require_json_content_type or origin_header or sec_fetch_site:
                return False, (415, {"error": "Content-Type must be application/json"})
        elif require_json_content_type and content_type != "application/json":
            return False, (415, {"error": "Content-Type must be application/json"})
        return True, None

    def _require_local_json_post(self) -> tuple[bool, tuple[int, dict] | None]:
        """Enforce JSON content-type and loopback Origin/Host (or trusted sidecar bridge secret) on mutations."""
        return self._require_local_post_guard(require_json_content_type=True)

    def _sync_server_workspace(self, *, force_derived: bool = False) -> None:
        sync = getattr(self.server, "_sync_workspace_if_changed", None)
        if callable(sync):
            sync(force_derived=force_derived)

    def _ensure_server_hydrated(self) -> None:
        ensure = getattr(self.server, "ensure_hydrated", None)
        if callable(ensure):
            ensure()

    def _wire_state(self, payload: dict, *, persist_cache: bool = False) -> dict:
        wire_fn = getattr(self.server, "_wire_dashboard_state", None)
        if callable(wire_fn):
            return wire_fn(payload, persist_cache=persist_cache)
        return payload if payload.get("unchanged") else _compact_http_dashboard_state(payload)

    def _handle_quick_note(self) -> None:
        ok, err = self._require_local_json_post()
        if not ok:
            status_code, err_payload = err
            self._reject(status_code, err_payload)
            return
        if self.server.sample_mode:
            self._reject(403, {"error": "sample mode is read-only; quick notes require a real workspace"})
            return
        workspace = self.server.active_workspace()
        if workspace is None:
            self._reject(409, {"error": "quick note requires a persisted project workspace"})
            return
        payload = self._read_json_or_reject()
        if payload is None:
            return

        req_project_id = payload.get("project_id")
        if req_project_id is not None:
            if not isinstance(req_project_id, str):
                self._json(400, {"error": "project_id must be a string"})
                return
            if req_project_id.strip() and req_project_id.strip() != self.server.active_project_id():
                self._json(403, {"error": "cannot write quick notes to a read-only preview project"})
                return

        text = payload.get("text", "")
        kind = payload.get("kind", "decision")
        title = str(payload.get("title") or "")
        topic = str(payload.get("topic") or "")
        auto_accept = bool(payload.get("auto_accept", False))
        client_nonce = str(payload.get("client_nonce") or "")
        review_note = str(payload.get("note") or "").strip()
        reviewer = str(payload.get("reviewer") or "").strip()

        if auto_accept:
            if self.server.review_callback is None:
                self._reject(409, {"error": "review is unavailable for this dashboard"})
                return
            if self.server.agent_inbox:
                if reviewer != self.server.agent_inbox.owner_id:
                    self._json(403, {"error": "configured project owner identity required"})
                    return
            elif not reviewer:
                self._json(400, {"error": "reviewer is required when auto_accept is enabled"})
                return

        from .quick_notes import append_quick_note

        self._ensure_server_hydrated()
        with self.server.state_lock:
            self._sync_server_workspace()
            existing_members = [
                resolve_member_id(ev, session_members=self.server._session_members(), route_documents=True)
                for ev in self.server.dashboard_events
                if is_public_raw_event(ev)
            ]
            human_members = []
            for m in existing_members:
                if m and m != "project-documents" and m not in human_members:
                    human_members.append(m)
            requested_member = str(payload.get("member_id") or "").strip()
            if requested_member and requested_member in human_members:
                target_member = requested_member
            else:
                intake_member = str(self.server.intake_status.get("member_id") or "").strip()
                target_member = (
                    intake_member
                    if intake_member and intake_member not in {"project-documents", "__local_owner__"}
                    else (human_members[0] if human_members else "solo")
                )

            try:
                note_meta = append_quick_note(
                    workspace,
                    self.server.dashboard_events,
                    text=text,
                    kind=kind,
                    member_id=target_member,
                    title=title,
                    topic=topic,
                    client_nonce=client_nonce,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError:
                self._json(503, {"error": "Quick note could not be saved. Retry shortly."})
                return

            accepted = False
            warning = None
            if auto_accept:
                try:
                    callback = self.server.review_callback
                    if len(inspect.signature(callback).parameters) >= 4:
                        rev_result = callback("accept_fact", note_meta["fact_id"], reviewer, review_note)
                    else:
                        rev_result = callback("accept_fact", note_meta["fact_id"], reviewer)
                    self.server.sync_review_state(rev_result)
                    accepted = True
                except (ValueError, OSError) as exc:
                    warning = str(exc)

            self.server.record_workspace_signature()
            wire_state = self._wire_state(self.server.dashboard_state(), persist_cache=True)
            self._json(200, {
                **wire_state,
                "quick_note": {
                    **note_meta,
                    "accepted": accepted,
                    **({"warning": warning} if warning else {}),
                },
            })

    def _handle_dispatch(self) -> None:
        ok, err = self._require_local_json_post()
        if not ok:
            status_code, err_payload = err
            self._reject(status_code, err_payload)
            return
        payload = self._read_json_or_reject()
        if payload is None:
            return

        req_project_id = payload.get("project_id")
        if req_project_id is not None:
            if not isinstance(req_project_id, str):
                self._json(400, {"error": "project_id must be a string"})
                return
            if req_project_id.strip() and req_project_id.strip() != self.server.active_project_id():
                self._json(403, {"error": "cannot write priority dispatches to a read-only preview project"})
                return

        fact_id = str(payload.get("fact_id") or "").strip()
        title = str(payload.get("title") or "").strip()
        value = str(payload.get("value") or "").strip()
        evidence_ids = payload.get("evidence_ids") if payload.get("evidence_ids") is not None else []
        mode = str(payload.get("mode") or "queue").strip() or "queue"
        note = str(payload.get("note") or "").strip()
        actor = str(payload.get("reviewer") or payload.get("actor") or "").strip()

        if self.server.agent_inbox and actor != self.server.agent_inbox.owner_id:
            self._json(403, {"error": "configured project owner identity required"})
            return
        if not fact_id or not value:
            self._json(400, {"error": "fact_id and value are required"})
            return
        if not isinstance(evidence_ids, list):
            self._json(400, {"error": "evidence_ids must be a list"})
            return

        if self.server.sample_mode:
            wire_state = self._wire_state(self.server.dashboard_state(), persist_cache=False)
            self._json(200, {
                **wire_state,
                "dispatch": {
                    "id": "sample-dispatch",
                    "fact_id": fact_id,
                    "title": title or value[:28],
                    "value": value,
                    "evidence_ids": [str(eid) for eid in evidence_ids if str(eid).strip()],
                    "actor": actor or "sample-owner",
                    "mode": mode,
                    "sample_mode": True,
                },
            })
            return

        self._ensure_server_hydrated()
        workspace = self.server.active_workspace()
        if workspace is None:
            self._reject(409, {"error": "priority dispatch requires a persisted project workspace"})
            return

        with self.server.state_lock:
            self._sync_server_workspace()
            try:
                dispatch_meta = record_priority_dispatch(
                    workspace,
                    fact_id=fact_id,
                    title=title,
                    value=value,
                    evidence_ids=evidence_ids,
                    actor=actor or "solo",
                    mode=mode,
                    note=note,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError:
                self._json(503, {"error": "Priority dispatch could not be saved. Retry shortly."})
                return
            self.server.dashboard_events[:] = workspace.load()
            self.server.record_workspace_signature()
            wire_state = self._wire_state(self.server.dashboard_state(), persist_cache=True)
            self._json(200, {**wire_state, "dispatch": dispatch_meta})

    def _touch_activity(self) -> None:
        cb = getattr(self.server, "activity_callback", None)
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _handle_scan_status(self) -> None:
        scan_job = None if self.server.sample_mode else self.server.project_scan_job
        status = scan_job.status() if scan_job else {"state": "unavailable"}
        if (
            self.server._hydration_ready.is_set()
            and status.get("state") == "complete"
            and status.get("project_id") == self.server.active_project_id()
        ):
            with self.server.state_lock:
                self._sync_server_workspace(force_derived=True)
        self._json(200, status)

    def do_GET(self) -> None:
        self._touch_activity()
        parsed = urlparse(self.path)
        if parsed.path == "/api/health":
            self._json(200, {
                "ok": True,
                "project_path": self.server.dashboard_project_path,
                "project_id": self.server.active_project_id(),
                "pid": os.getpid(),
                "sample_mode": self.server.sample_mode,
            })
            return
        if self.server.agent_inbox is not None or parsed.path.startswith('/api/agent'):
            if route_agent_request(self, parsed.path, 'GET'):
                return
        if parsed.path in STATIC_ASSETS:
            headers = {}
            if parsed.path == '/' and self.server.agent_inbox:
                if not self.server.owner_access.bootstrap_allowed(self):
                    self._json(403, {'error': 'open the local ProjectCompass address directly'})
                    return
                headers['Set-Cookie'] = self.server.owner_access.cookie_header()
            filename, content_type = STATIC_ASSETS[parsed.path]
            self._send(200, (STATIC_ROOT / filename).read_text(encoding="utf-8"), content_type, headers)
            return
        if parsed.path == "/api/state":
            query_map = parse_qs(parsed.query)
            project_id = query_map.get("project_id", [""])[0]
            if project_id and project_id != self.server.active_project_id():
                try:
                    self._json(200, self._wire_state(self.server.dashboard_state_for(project_id), persist_cache=False))
                except ValueError:
                    self._json(404, {"error": "project not found"})
                return
            since_version = _parse_since_version(parsed.query)
            if (
                not self.server._hydration_ready.is_set()
                and (
                    self.server._initial_cached_state_bytes is not None
                    or self.server._latest_state_snapshot_cache is not None
                )
            ):
                if since_version is None:
                    cached_bytes = self.server._initial_cached_state_bytes
                    if cached_bytes is not None:
                        self.server._first_state_served.set()
                        self._send(200, cached_bytes, "application/json; charset=utf-8")
                        return
                snap = self.server._latest_state_snapshot
                if snap is not None:
                    intake_payload = dict(self.server.intake_status)
                    intake_payload['refreshable'] = self.server.refresh_callback is not None
                    self.server._first_state_served.set()
                    if since_version is not None and since_version == self.server.dashboard_version:
                        cached_scan = snap.get('project_scan')
                        self._json(200, {
                            'unchanged': True,
                            'state_version': self.server.dashboard_version,
                            'intake': intake_payload,
                            'project_scan': dict(cached_scan) if isinstance(cached_scan, dict) else dict(self.server.project_scan_status),
                            'extraction': self.server.extraction_jobs.status() if self.server.extraction_jobs else {'enabled': False},
                            'agent_hints': snap.get('agent_hints') or {},
                            'hint_generation': {'enabled': False},
                        })
                    else:
                        snap_copy = dict(snap)
                        snap_copy['intake'] = intake_payload
                        snap_copy['state_version'] = self.server.dashboard_version
                        self._json(200, snap_copy)
                    return
            if not getattr(self.server, "sample_mode", False):
                pre_sync = getattr(self.server, "pre_sync_discovery", None)
                if callable(pre_sync):
                    pre_sync()

            def _fetch_wire() -> dict:
                payload = (
                    self.server.dashboard_state()
                    if since_version is None
                    else self.server.dashboard_state(since_version=since_version)
                )
                return self._wire_state(payload, persist_cache=True)

            lock = getattr(self.server, "state_lock", None)
            snap = getattr(self.server, "_latest_state_snapshot", None) if lock is not None else None
            if lock is not None:
                acquired = lock.acquire(timeout=0.35)
                if acquired:
                    try:
                        wire_payload = _fetch_wire()
                    finally:
                        lock.release()
                elif snap is not None:
                    wire_payload = _compact_http_dashboard_state(snap)
                else:
                    wire_payload = _fetch_wire()
            else:
                wire_payload = _fetch_wire()
            self._json(200, wire_payload)
            return
        if parsed.path == "/api/export":
            if self.server.agent_inbox and not self.server.owner_access.authorized(self):
                self._reject(403, {'error': 'local owner browser confirmation required'})
                return
            from .cognitive_export import export_state_by_format
            query = parse_qs(parsed.query)
            fmt = query.get("format", ["json"])[0]
            project_id = query.get("project_id", [""])[0].strip()
            if project_id and project_id != self.server.active_project_id():
                try:
                    export_state = self.server.dashboard_state_for(project_id)
                except ValueError:
                    self._json(404, {"error": "project not found"})
                    return
            else:
                self._ensure_server_hydrated()
                export_state = self.server.dashboard_state()
            body, content_type, filename = export_state_by_format(export_state, fmt)
            self._send(200, body, content_type, {'Content-Disposition': f'attachment; filename="{filename}"'})
            return
        if parsed.path == "/api/projects":
            if self.server.sample_mode or not self.server.workspace_root:
                self._json(200, [])
                return
            self._json(200, ProjectWorkspace.list_registered(self.server.workspace_root))
            return
        if parsed.path == "/api/projects/scan-status":
            self._handle_scan_status()
            return
        if parsed.path == "/api/evidence":
            query = parse_qs(parsed.query)
            evidence_id = query.get("id", [""])[0]
            project_id = query.get("project_id", [""])[0].strip()
            if project_id and project_id != self.server.active_project_id():
                try:
                    _, _, events, _, _, _, _ = self.server._load_saved_project(project_id)
                except ValueError:
                    self._json(404, {"error": "project not found"})
                    return
            else:
                self._ensure_server_hydrated()
                events = self.server.dashboard_events
            event = next((event for event in events if event.id == evidence_id), None)
            if event is None:
                self._json(404, {"error": "evidence not found", "evidence_id": evidence_id})
                return
            self._json(200, event.to_dict())
            return
        self._json(404, {"error": "not found"})

    def _handle_activate_project(self) -> None:
        ok, err = self._require_local_json_post()
        if not ok:
            status_code, err_payload = err
            self._reject(status_code, err_payload)
            return
        if self.server.sample_mode:
            self._reject(403, {"error": "sample mode cannot switch workspaces"})
            return
        payload = self._read_json_or_reject()
        if payload is None:
            return
        raw_path = payload.get("project_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            self._json(400, {"error": "project_path is required"})
            return
        try:
            target_root = parse_workspace_uri(raw_path)
            if not target_root.is_dir():
                raise ValueError(f"project_path directory not found: {target_root}")
            self._json(200, self._wire_state(self.server.activate_project_workspace(target_root), persist_cache=True))
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
        except (OSError, ValueError) as exc:
            self._json(400, {"error": str(exc)})

    def do_POST(self) -> None:
        self._touch_activity()
        parsed = urlparse(self.path)
        if self.server.agent_inbox is not None or parsed.path.startswith('/api/agent'):
            if route_agent_request(self, parsed.path, 'POST'):
                return
        ok, err = self._require_local_post_guard(
            require_json_content_type=parsed.path in {
                '/api/notes',
                '/api/dispatch',
                '/api/projects/activate',
                '/api/projects/scan',
                '/api/llm-mode',
            }
        )
        if not ok:
            status_code, err_payload = err
            self._reject(status_code, err_payload)
            return
        if self.server.agent_inbox and parsed.path in {'/api/review', '/api/notes', '/api/dispatch', '/api/extract', '/api/rescan', '/api/refresh', '/api/projects/scan', '/api/projects/activate', '/api/query-stats/clear', '/api/llm-mode'} and not self.server.owner_access.authorized(self):
            self._reject(403, {'error': 'local owner browser confirmation required'})
            return
        if parsed.path == '/api/projects/activate':
            self._handle_activate_project()
            return
        if parsed.path == '/api/dispatch':
            self._handle_dispatch()
            return
        if parsed.path == '/api/llm-mode':
            if self.server.sample_mode:
                self._reject(409, {'error': 'sample mode uses fixed local retrieval'})
                return
            payload = self._read_json_or_reject()
            if payload is None:
                return
            try:
                profile_id = str(payload.get('profile_id', '')).strip()
                if not profile_id:
                    raise ValueError('profile_id is required')
                from .llm_connector import set_active_llm_profile

                set_active_llm_profile(profile_id)
                self._ensure_server_hydrated()
                with self.server.state_lock:
                    self.server.investigation_cache.clear()
                    self.server.hint_cache.clear()
                    self._json(200, self._wire_state(self.server.dashboard_state(), persist_cache=False))
            except (ValueError, KeyError) as exc:
                self._json(400, {'error': str(exc)})
            return
        if parsed.path == '/api/notes':
            self._handle_quick_note()
            return
        if parsed.path == '/api/extract':
            self._ensure_server_hydrated()
            jobs = self.server.extraction_jobs
            if jobs is None:
                self._reject(409, {'error': 'live extraction is not enabled for this dashboard'})
                return
            payload = self._read_json_or_reject(optional=True)
            if payload is None:
                return
            try:
                if set(payload) - {'member_id'} or ('member_id' in payload and (
                        not isinstance(payload['member_id'], str) or not payload['member_id'].strip()
                        or len(payload['member_id']) > 160)):
                    raise ValueError('invalid extraction scope')
                started = jobs.start(focus_member=payload['member_id']) if 'member_id' in payload else jobs.start()
                self._json(202 if started else 409, {'started': started, 'extraction': jobs.status(),
                    **({} if started else {'error': '提取正在运行、没有新文本或已达到本次启动预算，请查看整理状态。'})})
            except (OSError, ValueError) as exc:
                self._json(400, {'error': type(exc).__name__ + ': extraction request or progress unavailable'})
            return
        if parsed.path == '/api/rescan':
            self._ensure_server_hydrated()
            if self.server.rescan_callback is None:
                self._reject(409, {'error': 'project rescan is not configured for this dashboard'})
                return
            if self._read_json_or_reject(optional=True) is None:
                return
            try:
                with self.server.state_lock:
                    self.server.project_scan_status = self.server.rescan_callback()
                    self._json(200, self._wire_state(self.server.dashboard_state(), persist_cache=True))
            except (OSError, ValueError) as exc:
                self._json(400, {'error': str(exc)})
            return
        if parsed.path == '/api/projects/scan':
            payload = self._read_json_or_reject()
            if payload is None:
                return
            try:
                project_path = Path(str(payload.get('project_path', ''))).expanduser().resolve(strict=True)
                if not project_path.is_dir() or self.server.project_scan_job is None:
                    raise ValueError('project scan is not configured')
                extract_docs = bool(payload.get('extract_docs', True))
                with_code_index = bool(payload.get('with_code_index', True))
                self._json(202, self.server.project_scan_job.start(project_path, extract_docs=extract_docs, with_code_index=with_code_index))
            except (OSError, ValueError, KeyError) as exc:
                self._json(400, {'error': str(exc)})
            return
        if parsed.path == '/api/projects/scan-status':
            self._handle_scan_status()
            return
        if parsed.path == "/api/refresh":
            self._ensure_server_hydrated()
            if self.server.refresh_callback is None:
                self._reject(409, {"error": "native intake is not configured for this project"})
                return
            if self._read_json_or_reject(optional=True) is None:
                return
            try:
                since_version = _parse_since_version(parsed.query)
                if not getattr(self.server, "sample_mode", False):
                    pre_sync = getattr(self.server, "pre_sync_discovery", None)
                    if callable(pre_sync):
                        pre_sync()
                with self.server.state_lock:
                    self.server.intake_status = self.server.refresh_callback()
                    self._sync_server_workspace()
                    payload = (
                        self.server.dashboard_state()
                        if since_version is None
                        else self.server.dashboard_state(since_version=since_version)
                    )
                    self._json(200, self._wire_state(payload, persist_cache=True))
            except (OSError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if parsed.path == "/api/query-stats/clear":
            self._ensure_server_hydrated()
            self.server.clear_query_statistics()
            self._json(200, self._wire_state(self.server.dashboard_state(), persist_cache=False))
            return
        if parsed.path == "/api/investigate":
            payload = self._read_json_or_reject()
            if payload is None:
                return
            try:
                raw_question = payload.get("question", "")
                if not isinstance(raw_question, str) or not raw_question.strip():
                    raise ValueError("question is required")
                question = raw_question.strip()
                raw_project_id = payload.get("project_id", "")
                if raw_project_id is None:
                    project_id = ""
                elif isinstance(raw_project_id, str):
                    project_id = raw_project_id.strip()
                else:
                    raise ValueError("project_id must be a string")
                if project_id and project_id != self.server.active_project_id():
                    self._json(200, self.server.investigate_for(project_id, question))
                else:
                    self._ensure_server_hydrated()
                    with self.server.state_lock:
                        self._sync_server_workspace()
                    self._json(200, self.server.investigate(question, current_member=self.server.intake_status.get('member_id')))
            except InvestigationStateChanged as exc:
                self._json(409, {'error': str(exc)})
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
            except (ValueError, KeyError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if parsed.path != "/api/review":
            self._reject(404, {"error": "not found"})
            return
        self._ensure_server_hydrated()
        if self.server.review_callback is None:
            self._reject(409, {"error": "review is unavailable for this dashboard"})
            return
        payload = self._read_json_or_reject()
        if payload is None:
            return
        try:
            action = str(payload.get("action", "confirm_relation"))
            target_id = str(payload.get("relation_id" if action == "confirm_relation" else "fact_id", ""))
            reviewer = str(payload.get("reviewer", ""))
            note = str(payload.get("note", "")).strip()
            if self.server.agent_inbox and reviewer != self.server.agent_inbox.owner_id:
                self._json(403, {'error': 'configured project owner identity required'})
                return
            if not target_id:
                raise ValueError("relation_id or fact_id is required")
            with self.server.state_lock:
                try:
                    callback = self.server.review_callback
                    if len(inspect.signature(callback).parameters) >= 4:
                        result = callback(action, target_id, reviewer, note)
                    else:
                        result = callback(action, target_id, reviewer)
                except OSError:
                    self._json(503, {'error': 'Review could not be saved. Refresh the board before explicitly retrying.'})
                    return
                self.server.sync_review_state(result)
                self._json(200, self._wire_state(self.server.dashboard_state(), persist_cache=True))
        except (ValueError, KeyError) as exc:
            self._json(400, {"error": str(exc)})


def _load_workspace_bundle(
    ws_root: Path,
    resolved: Path,
    *,
    defer_initial_bind: bool = True,
) -> dict:
    from .cli import _review_callback
    from .local_plugin import cold_start_bootstrap_workspace
    from .onboarding import load_workspace_derived_context
    from .project_refresh import ProjectRescan
    from .transcript_watcher import AutoTranscriptIntake, infer_primary_human_member

    ws = ProjectWorkspace(ws_root, resolved)
    if ws.exists():
        events, confirmed, history, fact_reviews = ws.load_full_state()
    else:
        events, _ = cold_start_bootstrap_workspace(ws)
        confirmed, history, fact_reviews = ws.load_review_state() if ws.exists() else ([], [], [])
    rescan_helper = ProjectRescan(ws, events, extract_docs=True)
    human_member = infer_primary_human_member(events, history)
    auto_intake = AutoTranscriptIntake(
        resolved,
        ws,
        member_id=human_member,
        initial_events=events,
        include_tools=True,
        defer_initial_bind=defer_initial_bind,
    )
    initial_intake_status = (
        dict(auto_intake._last_status)
        if defer_initial_bind
        else auto_intake.initial_status(events)
    )
    derived_ctx = load_workspace_derived_context(ws)
    return {
        "ws_root": ws_root,
        "resolved": resolved,
        "ws": ws,
        "events": events,
        "confirmed": confirmed,
        "history": history,
        "fact_reviews": fact_reviews,
        "rescan_helper": rescan_helper,
        "auto_intake": auto_intake,
        "initial_intake_status": initial_intake_status,
        "derived_ctx": derived_ctx,
        "_review_callback_fn": _review_callback,
    }


class DashboardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(
        self,
        server_address,
        events: list[EvidenceEvent],
        project_path: str | None = None,
        confirmed_relations=(),
        review_history=(),
        fact_reviews=(),
        review_callback: ReviewCallback | None = None,
        refresh_callback: Callable[[], dict] | None = None,
        intake_status: dict | None = None,
        sample_mode: bool = False,
        rescan_callback: Callable[[], dict] | None = None,
        extraction_jobs=None,
        agent_inbox=None,
        reason_preview=None,
        workspace_root=None,
        project_scan_job=None,
        derived_context: DerivedContext | None = None,
        auto_doc_sync: Callable[[], dict | None] | None = None,
        auto_transcript_sync: Callable[[], dict | None] | None = None,
        pre_transcript_discover: Callable[[], None] | None = None,
        sidecar_internal_secret: str | None = None,
        activity_callback: Callable[[], None] | None = None,
        initial_cached_snapshot: dict | bytes | None = None,
    ):
        if reason_preview and (sample_mode or not reason_preview.matches_project(project_path)):
            raise ValueError('reason preview requires its bound real project')
        if agent_inbox and (server_address[0] not in {'127.0.0.1', 'localhost'} or sample_mode or
                            project_path is None or Path(project_path).resolve() != agent_inbox.workspace.project_path or
                            events is not agent_inbox.events):
            raise ValueError('Agent API requires the same persisted project and loopback-only real dashboard')
        self.state_lock = RLock()
        self.dashboard_events = events
        self.dashboard_project_path = project_path
        self.dashboard_confirmed_relations = list(confirmed_relations)
        self.dashboard_review_history = list(review_history)
        self.dashboard_fact_reviews = list(fact_reviews)
        self.review_callback = review_callback
        self.refresh_callback = refresh_callback
        self.intake_status = dict(intake_status or {"enabled": False})
        self.sample_mode = sample_mode
        self.rescan_callback = rescan_callback
        self.auto_doc_sync = auto_doc_sync
        self.auto_transcript_sync = auto_transcript_sync
        self.pre_transcript_discover = pre_transcript_discover
        self.sidecar_internal_secret = sidecar_internal_secret
        self.activity_callback = activity_callback
        self.project_scan_status = {
            'enabled': rescan_callback is not None,
            'last_checked_at': (datetime.now(timezone.utc).isoformat() if (rescan_callback is not None and not sample_mode) else None),
        }
        self.extraction_jobs = extraction_jobs
        self.agent_inbox = agent_inbox
        self.reason_preview = reason_preview
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        if project_scan_job is None and self.workspace_root is not None and not sample_mode:
            from .project_scan_job import ProjectScanJob

            project_scan_job = ProjectScanJob(self.workspace_root)
        self.project_scan_job = project_scan_job
        self.derived_context = derived_context
        self.owner_access = OwnerBrowserAccess() if agent_inbox else None
        if extraction_jobs:
            extraction_jobs.bind(self.state_lock)
        self.dashboard_version = 0
        self.last_dashboard_revision = None
        self._workspace_signature = None
        self._workspace_epoch = 0
        self._cache_write_seq = 0
        if not self.sample_mode and self.workspace_root and self.dashboard_project_path and initial_cached_snapshot is None:
            ws = self.active_workspace()
            if ws is not None and ws.exists():
                self._workspace_signature = ws.state_stat_signature()
                if self.derived_context is None:
                    from .onboarding import load_workspace_derived_context
                    self.derived_context = load_workspace_derived_context(ws)
        self.investigation_cache = {}
        self._hint_cache = None
        self.query_stats = {'total': 0, 'cache_hits': 0, 'questions': {}, 'recent': []}
        self._cached_base_state_key = None
        self._cached_base_state = None
        self._latest_state_snapshot_cache: dict | None = None
        self._last_saved_cache_sigs = None
        self._hydration_ready = Event()
        self._first_state_served = Event()
        self._initial_cached_state_bytes: bytes | None = None
        if isinstance(initial_cached_snapshot, (bytes, bytearray)):
            self._initial_cached_state_bytes = bytes(initial_cached_snapshot)
        elif isinstance(initial_cached_snapshot, dict):
            seeded = dict(initial_cached_snapshot)
            seeded_intake = dict(self.intake_status)
            seeded_intake['refreshable'] = self.refresh_callback is not None
            seeded['intake'] = seeded_intake
            seeded['sample_mode'] = self.sample_mode
            seeded['state_version'] = self.dashboard_version
            self._latest_state_snapshot_cache = seeded
            self._initial_cached_state_bytes = json.dumps(seeded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        else:
            from .agent_hints import AsyncHintCache

            self._hint_cache = AsyncHintCache(enable_llm=_async_llm_hints_enabled())
            self._hydration_ready.set()
            self._first_state_served.set()
        self._cached_revision_stamp = None
        self._cached_revision_hex = None
        self._rev_prefix_keys: list[tuple[int, str, int, int, int]] = []
        self._rev_prefix_hasher = None
        self._projection_reducer = None
        self._event_dict_cache: dict[tuple[int, int, int], tuple[str, int, dict]] = {}
        self._cached_derived_current: bool | None = None
        self._last_derived_check_mono: float = 0.0
        super().__init__(server_address, _DashboardHandler)

    @property
    def _latest_state_snapshot(self) -> dict | None:
        snap = self._latest_state_snapshot_cache
        if snap is not None:
            return snap
        raw_bytes = self._initial_cached_state_bytes
        if raw_bytes is None:
            return None
        try:
            loaded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(loaded, dict):
            return None
        intake_payload = dict(self.intake_status)
        intake_payload["refreshable"] = self.refresh_callback is not None
        loaded["intake"] = intake_payload
        loaded["sample_mode"] = self.sample_mode
        loaded["state_version"] = self.dashboard_version
        if not isinstance(loaded.get("project_scan"), dict):
            loaded["project_scan"] = dict(self.project_scan_status)
        if self._initial_cached_state_bytes is raw_bytes and not self._hydration_ready.is_set():
            self._latest_state_snapshot_cache = loaded
            return loaded
        return self._latest_state_snapshot_cache

    @_latest_state_snapshot.setter
    def _latest_state_snapshot(self, value: dict | None) -> None:
        self._latest_state_snapshot_cache = value

    @property
    def hint_cache(self):
        if self._hint_cache is None:
            from .agent_hints import AsyncHintCache

            self._hint_cache = AsyncHintCache(enable_llm=_async_llm_hints_enabled())
        return self._hint_cache

    @hint_cache.setter
    def hint_cache(self, value) -> None:
        self._hint_cache = value

    def ensure_hydrated(self, timeout: float = 20.0) -> None:
        self._first_state_served.set()
        if not self._hydration_ready.is_set():
            self._hydration_ready.wait(timeout=timeout)

    def _reset_state_caches(self, *, bump_version: bool = True, clear_event_dicts: bool = False) -> None:
        self._initial_cached_state_bytes = None
        self._cached_base_state_key = None
        self._cached_base_state = None
        self._latest_state_snapshot_cache = None
        self.last_dashboard_revision = None
        self._cached_revision_stamp = None
        self._cached_revision_hex = None
        self._last_saved_cache_sigs = None
        self._cache_write_seq += 1
        if clear_event_dicts:
            self._event_dict_cache.clear()
            self._rev_prefix_keys.clear()
            self._rev_prefix_hasher = None
            if self._projection_reducer is not None:
                self._projection_reducer.reset()
            self._cached_derived_current = None
            self._last_derived_check_mono = 0.0
        if bump_version:
            self.dashboard_version += 1

    def _wire_dashboard_state(self, payload: dict, *, persist_cache: bool = False) -> dict:
        if payload.get("unchanged"):
            return payload
        wire_payload = _compact_http_dashboard_state(payload)
        if persist_cache:
            self._maybe_persist_dashboard_cache(wire_payload)
        return wire_payload

    def _maybe_persist_dashboard_cache(self, compact_payload: dict) -> None:
        with self.state_lock:
            if self.sample_mode or not self._hydration_ready.is_set() or not self.workspace_root or not self.dashboard_project_path:
                return
            ws = self.active_workspace()
            if ws is None or not ws.exists():
                return
            state_sig = ws.state_stat_signature()
            if state_sig is None:
                return
            code_sig = _code_index_stat_signature(ws)
            combined = (state_sig, code_sig)
            if combined == self._last_saved_cache_sigs and (ws.state_path.parent / _DASHBOARD_CACHE_FILENAME).is_file():
                return
            self._cache_write_seq += 1
            seq = self._cache_write_seq
            wire_bytes = _encode_dashboard_cache_payload_bytes(compact_payload)

            def _on_written() -> None:
                with self.state_lock:
                    if seq == self._cache_write_seq:
                        self._last_saved_cache_sigs = combined

            save_dashboard_state_cache_async(
                ws,
                state_sig,
                code_sig,
                wire_bytes=wire_bytes,
                seq=seq,
                seq_getter=lambda: self._cache_write_seq,
                on_written=_on_written,
            )

    def _apply_workspace_bundle(
        self,
        bundle: dict,
        *,
        update_intake_status: bool = True,
        reset_caches: bool = True,
        clear_event_dicts: bool = False,
    ):
        ws = bundle["ws"]
        resolved = bundle["resolved"]
        self.workspace_root = bundle["ws_root"]
        self.dashboard_project_path = str(resolved)
        self.dashboard_events[:] = bundle["events"]
        review_cb, confirmed, history, fact_reviews = bundle["_review_callback_fn"](
            self.dashboard_events,
            ws,
            str(resolved),
            bundle["confirmed"],
            bundle["history"],
            bundle["fact_reviews"],
        )
        self.dashboard_confirmed_relations[:] = confirmed
        self.dashboard_review_history[:] = history
        self.dashboard_fact_reviews[:] = fact_reviews
        self.review_callback = review_cb
        auto_intake = bundle["auto_intake"]
        rescan_helper = bundle["rescan_helper"]
        rescan_helper.events = self.dashboard_events
        self.refresh_callback = lambda: auto_intake.sync(self.dashboard_events, min_interval_sec=0.0)
        if update_intake_status:
            self.intake_status = dict(bundle["initial_intake_status"])
        self.rescan_callback = rescan_helper.refresh
        self.auto_doc_sync = rescan_helper.sync_if_docs_changed
        self.auto_transcript_sync = lambda: auto_intake.sync(self.dashboard_events, min_interval_sec=1.5)
        self.pre_transcript_discover = auto_intake.pre_discover
        self.project_scan_status = {
            "enabled": True,
            "last_checked_at": datetime.now(timezone.utc).isoformat(),
        }
        if self.project_scan_job is None or self.project_scan_job.workspace_root != self.workspace_root:
            from .project_scan_job import ProjectScanJob

            self.project_scan_job = ProjectScanJob(self.workspace_root)
        self.derived_context = bundle["derived_ctx"]
        self._workspace_signature = ws.state_stat_signature() if ws.exists() else None
        if reset_caches:
            self._reset_state_caches(bump_version=True, clear_event_dicts=clear_event_dicts)
        return auto_intake

    def start_deferred_hydration_and_intake(self, ws_root: Path, expected_project_path: str) -> None:
        """Hydrate workspace state on a background thread after returning a cached snapshot for instant startup."""
        if self.sample_mode or not expected_project_path:
            self._hydration_ready.set()
            return
        with self.state_lock:
            expected_epoch = self._workspace_epoch

        def _worker() -> None:
            auto_intake = None
            try:
                # Let the first /api/state response flush before importing heavy modules & grabbing GIL.
                self._first_state_served.wait(timeout=0.8)
                with self.state_lock:
                    if self._workspace_epoch != expected_epoch or self.dashboard_project_path != expected_project_path:
                        return
                resolved = Path(expected_project_path).resolve()
                bundle = _load_workspace_bundle(ws_root, resolved, defer_initial_bind=True)
                with self.state_lock:
                    if self._workspace_epoch != expected_epoch or self.dashboard_project_path != expected_project_path:
                        return
                    auto_intake = self._apply_workspace_bundle(bundle, update_intake_status=False, reset_caches=True)
            except (OSError, ValueError) as exc:
                with self.state_lock:
                    if self._workspace_epoch == expected_epoch and self.dashboard_project_path == expected_project_path:
                        self.intake_status = {
                            **dict(self.intake_status),
                            "enabled": False,
                            "syncing": False,
                            "updated": False,
                            "refreshable": False,
                            "error": f"工作区加载失败：{exc}",
                        }
                return
            finally:
                self._hydration_ready.set()

            if auto_intake is not None:
                self._run_deferred_intake_sync_inline(
                    auto_intake,
                    expected_project_path,
                    expected_epoch=expected_epoch,
                )

        Thread(target=_worker, daemon=True).start()

    def _run_deferred_intake_sync_inline(
        self,
        auto_intake,
        expected_project_path: str,
        *,
        expected_epoch: int | None = None,
    ) -> None:
        if self.sample_mode or auto_intake is None or not expected_project_path:
            return
        try:
            self.pre_sync_discovery()
            if getattr(auto_intake, "_last_discover_mono", 0.0) == 0.0:
                pre_discover_fn = getattr(auto_intake, "pre_discover", None)
                if callable(pre_discover_fn):
                    pre_discover_fn(force=True)
        except (OSError, ValueError):
            pass
        with self.state_lock:
            if (expected_epoch is not None and self._workspace_epoch != expected_epoch) or self.dashboard_project_path != expected_project_path:
                return
            try:
                status = auto_intake.sync(self.dashboard_events, min_interval_sec=0.0)
            except (OSError, ValueError):
                status = {"enabled": False, "channel": "antigravity"}
            if isinstance(status, dict):
                self.intake_status = status
                if status.get("updated"):
                    ws = self.active_workspace()
                    if ws is not None and ws.exists():
                        try:
                            fresh_events, confirmed, history, fact_reviews = ws.load_full_state()
                        except (OSError, ValueError):
                            fresh_events = None
                        if fresh_events is not None:
                            self.dashboard_events[:] = fresh_events
                            self.dashboard_confirmed_relations[:] = confirmed
                            self.dashboard_review_history[:] = history
                            self.dashboard_fact_reviews[:] = fact_reviews
                            sync_cb = getattr(self.review_callback, "sync_from_disk", None)
                            if callable(sync_cb):
                                sync_cb(confirmed, history, fact_reviews)
                            self._workspace_signature = ws.state_stat_signature()
            self._reset_state_caches(bump_version=True)

    def pre_sync_discovery(self) -> None:
        discover_fn = getattr(self, "pre_transcript_discover", None)
        if not self.sample_mode and callable(discover_fn):
            try:
                discover_fn()
            except (OSError, ValueError):
                pass

    def start_deferred_intake_sync(
        self,
        auto_intake,
        expected_project_path: str,
        *,
        expected_epoch: int | None = None,
    ) -> None:
        """Run initial transcript discovery and sync off the startup/switch critical path."""
        if self.sample_mode or auto_intake is None or not expected_project_path:
            return
        if expected_epoch is None:
            with self.state_lock:
                expected_epoch = self._workspace_epoch
        Thread(
            target=self._run_deferred_intake_sync_inline,
            args=(auto_intake, expected_project_path),
            kwargs={"expected_epoch": expected_epoch},
            daemon=True,
        ).start()

    def _session_members(self) -> dict[str, str]:
        if self.intake_status.get('enabled') and self.intake_status.get('thread_id') and self.intake_status.get('member_id'):
            return {self.intake_status['thread_id']: self.intake_status['member_id']}
        return {}

    def active_workspace(self):
        if self.sample_mode or not self.workspace_root or not self.dashboard_project_path:
            return None
        try:
            return ProjectWorkspace(self.workspace_root, self.dashboard_project_path)
        except (OSError, ValueError):
            return None

    def activate_project_workspace(self, target_root: str | Path, *, workspace_root: str | Path | None = None) -> dict:
        """Dynamically switch this dashboard server to a new local project workspace."""
        if self.sample_mode:
            raise PermissionError("sample mode is read-only")
        if self.agent_inbox:
            raise PermissionError("cannot switch bound team agent server workspace")
        resolved = parse_workspace_uri(target_root)
        if not resolved.is_dir():
            raise ValueError(f"project_path directory not found: {resolved}")
        current_path = self.dashboard_project_path
        if current_path and not self._hydration_ready.is_set():
            try:
                if Path(current_path).expanduser().resolve() == resolved:
                    self.ensure_hydrated()
            except OSError:
                pass
        with self.state_lock:
            if self.dashboard_project_path:
                try:
                    if Path(self.dashboard_project_path).expanduser().resolve() == resolved:
                        return self.dashboard_state()
                except OSError:
                    pass
            ws_root = Path(workspace_root).expanduser().resolve() if workspace_root else (resolved / ".project-memory")
            bundle = _load_workspace_bundle(ws_root, resolved, defer_initial_bind=True)
            self._workspace_epoch += 1
            self._first_state_served.set()
            self._hydration_ready.set()
            auto_intake = self._apply_workspace_bundle(
                bundle,
                update_intake_status=True,
                reset_caches=True,
                clear_event_dicts=True,
            )
            from .agent_hints import AsyncHintCache

            self.investigation_cache.clear()
            self.hint_cache = AsyncHintCache(enable_llm=_async_llm_hints_enabled())
            self.start_deferred_intake_sync(auto_intake, str(resolved), expected_epoch=self._workspace_epoch)
            return self.dashboard_state()

    def record_workspace_signature(self) -> None:
        ws = self.active_workspace()
        if ws is not None and ws.exists():
            self._workspace_signature = ws.state_stat_signature()

    def _sync_workspace_if_changed(self, *, force_derived: bool = False) -> bool:
        """Reload persisted workspace state in-place when modified by another process (e.g. compass-mcp)."""
        force_reload = False
        if not self.sample_mode and callable(self.auto_doc_sync):
            try:
                scan_status = self.auto_doc_sync()
            except (OSError, ValueError):
                scan_status = None
            if isinstance(scan_status, dict):
                self.project_scan_status = scan_status
                if scan_status.get("updated"):
                    force_reload = True
        if not self.sample_mode and callable(self.auto_transcript_sync):
            try:
                tx_status = self.auto_transcript_sync()
            except (OSError, ValueError):
                tx_status = None
            if isinstance(tx_status, dict):
                self.intake_status = tx_status
                if tx_status.get("updated"):
                    force_reload = True
        ws = self.active_workspace()
        if ws is None or not ws.exists():
            return force_reload
        sig = ws.state_stat_signature()
        if sig is None:
            return force_reload
        changed = force_reload or (sig != self._workspace_signature)
        if changed:
            fresh_events, confirmed, history, fact_reviews = ws.load_full_state()
            self.dashboard_events[:] = fresh_events
            self.dashboard_confirmed_relations[:] = confirmed
            self.dashboard_review_history[:] = history
            self.dashboard_fact_reviews[:] = fact_reviews
            sync_cb = getattr(self.review_callback, "sync_from_disk", None)
            if callable(sync_cb):
                sync_cb(confirmed, history, fact_reviews)
            self._workspace_signature = sig
        if force_derived or changed:
            from .onboarding import load_workspace_derived_context
            loaded_ctx = load_workspace_derived_context(ws)
            if loaded_ctx is not None:
                self.derived_context = loaded_ctx
        return changed

    def dashboard_state(self, *, since_version: int | None = None) -> dict:
        with self.state_lock:
            self._sync_workspace_if_changed()
            revision = self.state_revision()
            if self.last_dashboard_revision is not None and revision != self.last_dashboard_revision:
                self.dashboard_version += 1
            self.last_dashboard_revision = revision
            intake_payload = dict(self.intake_status)
            intake_payload['refreshable'] = self.refresh_callback is not None
            if (
                since_version is not None
                and since_version == self.dashboard_version
                and self._latest_state_snapshot is not None
            ):
                hints, hint_gen = self.hint_cache.get_or_schedule(
                    revision,
                    self._latest_state_snapshot,
                    sample_mode=self.sample_mode,
                )
                return {
                    'unchanged': True,
                    'state_version': self.dashboard_version,
                    'intake': intake_payload,
                    'project_scan': dict(self.project_scan_status),
                    'extraction': self.extraction_jobs.status() if self.extraction_jobs else {'enabled': False},
                    'agent_hints': hints,
                    'hint_generation': hint_gen,
                }
            session_members = self._session_members()
            base_key = (
                revision,
                self.dashboard_project_path,
                id(self.derived_context),
                tuple(sorted(session_members.items())),
            )
            if base_key == self._cached_base_state_key and self._cached_base_state is not None:
                result = dict(self._cached_base_state)
                if isinstance(result.get('project'), dict):
                    result['project'] = dict(result['project'])
                if self.derived_context is not None and self.dashboard_project_path and isinstance(result.get('derived_context'), dict):
                    source_path = Path(self.dashboard_project_path).resolve() / self.derived_context.source_ref
                    result['derived_context'] = dict(result['derived_context'])
                    result['derived_context']['current'] = self.derived_context.source_current(source_path)
            else:
                from .dashboard import ProjectionReducer

                if self._projection_reducer is None:
                    self._projection_reducer = ProjectionReducer()
                result = self._projection_reducer.compute(
                    self.dashboard_events,
                    self.dashboard_project_path,
                    self.dashboard_confirmed_relations,
                    self.dashboard_review_history,
                    self.dashboard_fact_reviews,
                    session_members=session_members,
                    derived_context=self.derived_context,
                )
                result['priority_dispatches'] = extract_priority_dispatches(self.dashboard_events)
                result['team_templates'] = list_team_templates()
                if self.reason_preview:
                    result['reason_preview'] = self.reason_preview.project(self.dashboard_events)
                if self.sample_mode:
                    demo_title = next(
                        (str((ev.metadata or {}).get("demo_title") or "").strip() for ev in self.dashboard_events if (ev.metadata or {}).get("demo_title")),
                        "",
                    )
                    result['project']['name'] = demo_title or 'Sample project'
                self._cached_base_state_key = base_key
                self._cached_base_state = dict(result)

            result['intake'] = intake_payload
            result['sample_mode'] = self.sample_mode
            result['project_scan'] = dict(self.project_scan_status)
            result['state_version'] = self.dashboard_version
            result['extraction'] = self.extraction_jobs.status() if self.extraction_jobs else {'enabled': False}
            result['agent_api'] = self.agent_inbox.public_status() if self.agent_inbox else {'enabled': False}
            from .llm_connector import public_llm_status
            result['projects'] = [] if self.sample_mode else (ProjectWorkspace.list_registered(self.workspace_root) if self.workspace_root else [])
            result['investigation_stats'] = self.query_statistics()
            result['llm_status'] = public_llm_status()
            hints, hint_gen = self.hint_cache.get_or_schedule(
                revision,
                result,
                sample_mode=self.sample_mode,
            )
            result['agent_hints'] = hints
            result['hint_generation'] = hint_gen
            self._latest_state_snapshot = result
            return result

    def active_project_id(self) -> str | None:
        if not self.dashboard_project_path:
            return None
        from hashlib import sha1
        return sha1(str(Path(self.dashboard_project_path).resolve()).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]

    def _load_saved_project(self, project_id: str):
        if self.sample_mode:
            raise ValueError("sample mode does not expose saved projects")
        from .onboarding import load_workspace_derived_context
        projects = ProjectWorkspace.list_registered(self.workspace_root) if self.workspace_root else []
        entry = next((item for item in projects if item["project_id"] == project_id), None)
        if entry is None:
            raise ValueError("project not found")
        workspace = ProjectWorkspace(self.workspace_root, entry["project_path"])
        events, confirmed, history, reviews = workspace.load_full_state()
        derived_ctx = load_workspace_derived_context(workspace)
        return entry, projects, events, confirmed, history, reviews, derived_ctx

    def dashboard_state_for(self, project_id: str) -> dict:
        from .dashboard import build_dashboard_state

        entry, projects, events, confirmed, history, reviews, derived_ctx = self._load_saved_project(project_id)
        payload = build_dashboard_state(
            events,
            entry["project_path"],
            confirmed,
            history,
            reviews,
            derived_context=derived_ctx,
        )
        payload["project"]["read_only"] = True
        payload["projects"] = projects
        return payload

    def investigate_for(self, project_id: str, question: str) -> dict:
        from .agent_hints import synthesize_investigation_summary
        from .investigator import investigate
        from .llm_connector import public_llm_status

        try:
            _, _, events, confirmed, _, reviews, derived_ctx = self._load_saved_project(project_id)
        except ValueError as exc:
            raise LookupError(str(exc)) from exc
        answer = investigate(events, question, reviews, list(confirmed), derived_context=derived_ctx).to_dict()
        answer["memory"] = {"enabled": False}
        answer["sample_mode"] = False
        answer["cache"] = {"hit": False, "state_revision": ""}
        llm_info = public_llm_status()
        answer["llm_status"] = llm_info
        if llm_info.get("enabled"):
            summary = synthesize_investigation_summary(question, answer)
            if summary:
                answer["semantic_summary"] = summary
        return answer

    def sync_review_state(self, payload: dict) -> None:
        raw_relations = payload.get("confirmed_relations", [])
        raw_history = payload.get("review_history", [])
        raw_fact_reviews = payload.get("fact_reviews", [])
        if not isinstance(raw_relations, list) or not isinstance(raw_history, list) or not isinstance(raw_fact_reviews, list):
            raise ValueError("review response has invalid state")
        self.dashboard_confirmed_relations = [EvidenceRelation.from_dict(value) for value in raw_relations]
        self.dashboard_review_history = [dict(value) for value in raw_history]
        self.dashboard_fact_reviews = [dict(value) for value in raw_fact_reviews]

    def server_close(self):
        if self.extraction_jobs:
            self.extraction_jobs.close()
        super().server_close()

    def state_revision(self):
        derived_current = self._cached_derived_current
        if self.derived_context is not None and self.dashboard_project_path:
            now_mono = time.monotonic()
            if derived_current is None or (now_mono - self._last_derived_check_mono) >= 5.0:
                derived_current = self.derived_context.source_current(
                    Path(self.dashboard_project_path).resolve() / self.derived_context.source_ref
                )
                self._cached_derived_current = derived_current
                self._last_derived_check_mono = now_mono
        else:
            derived_current = None
        stamp = (
            tuple(
                (id(ev), len(ev.metadata), len(ev.metadata.get('facts') or ()) if isinstance(ev.metadata, dict) else 0)
                for ev in self.dashboard_events
            ),
            tuple(
                (r.get('fact_id'), r.get('action'), r.get('observed_at'), r.get('reviewer'))
                for r in self.dashboard_fact_reviews
            ),
            len(self.dashboard_review_history),
            repr(self.dashboard_review_history[-1]) if self.dashboard_review_history else '',
            tuple(id(rel) for rel in self.dashboard_confirmed_relations),
            self.reason_preview.revision if self.reason_preview else None,
            derived_current,
        )
        if stamp == self._cached_revision_stamp and self._cached_revision_hex is not None:
            return self._cached_revision_hex
        current_keys = [
            (id(ev), ev.id, len(ev.content), len(ev.metadata), len(ev.metadata.get('facts') or ()) if isinstance(ev.metadata, dict) else 0)
            for ev in self.dashboard_events
        ]
        prefix_len = 0
        if self._rev_prefix_hasher is not None and len(current_keys) >= len(self._rev_prefix_keys):
            if current_keys[:len(self._rev_prefix_keys)] == self._rev_prefix_keys:
                prefix_len = len(self._rev_prefix_keys)
        hasher = self._rev_prefix_hasher.copy() if (prefix_len > 0 and self._rev_prefix_hasher is not None) else hashlib.sha256()
        for event in self.dashboard_events[prefix_len:]:
            encoded_line = json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            hasher.update(encoded_line)
            hasher.update(b"\n")
        self._rev_prefix_keys = current_keys
        self._rev_prefix_hasher = hasher.copy()
        value = {
            'events_sha256': hasher.hexdigest(),
            'reviews': self.dashboard_fact_reviews,
            'history': self.dashboard_review_history,
            'relations': [relation.to_dict() for relation in self.dashboard_confirmed_relations],
        }
        if self.reason_preview:
            value['reason_preview'] = self.reason_preview.revision
        if derived_current is not None:
            value['source_current'] = derived_current
        digest = hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
        self._cached_revision_stamp = stamp
        self._cached_revision_hex = digest
        return digest

    def investigate(self, question: str, current_member: str | None = None) -> dict:
        from .agent_hints import synthesize_investigation_summary
        from .investigator import investigate
        from .llm_connector import public_llm_status

        with self.state_lock:
            revision = self.state_revision()
            self.query_stats['total'] += 1
            self.query_stats['questions'][question] = self.query_stats['questions'].get(question, 0) + 1
            active_profile = "local" if self.sample_mode else str(public_llm_status().get("active_profile") or "local")
            cache_key = (revision, current_member or "", active_profile, question)
            if cache_key in self.investigation_cache:
                self.query_stats['cache_hits'] += 1
                cached = deepcopy(self.investigation_cache[cache_key])
                cached["cache"] = {"hit": True, "state_revision": revision}
                self._record_query(question, revision, True, len(cached.get('evidence_gaps', [])))
                return cached
            events = [EvidenceEvent.from_dict(event.to_dict()) for event in self.dashboard_events]
            reviews = [dict(review) for review in self.dashboard_fact_reviews]
            relations = list(self.dashboard_confirmed_relations)
            options = {'session_members': {self.intake_status['thread_id']: self.intake_status['member_id']}
                           if self.intake_status.get('enabled') and self.intake_status.get('thread_id') and self.intake_status.get('member_id') else {}}
            answer = investigate(events, question, reviews, relations, current_member=current_member, derived_context=self.derived_context, **options).to_dict()
            if self.reason_preview:
                answer = self.reason_preview.for_answer(answer, events)
            if revision != self.state_revision():
                raise InvestigationStateChanged('Project state changed during investigation. Ask again for the current state.')
            llm_info = {"enabled": False, "mode": "local", "model": "", "provider_label": "本地检索"} if self.sample_mode else public_llm_status()
            answer['memory'] = {'enabled': False}
            answer['sample_mode'] = self.sample_mode
            answer['llm_status'] = llm_info
            answer['cache'] = {'hit': False, 'state_revision': revision}

        if llm_info.get("enabled") and not self.sample_mode:
            summary = synthesize_investigation_summary(question, answer)
            if summary:
                answer["semantic_summary"] = summary

        with self.state_lock:
            if revision == self.state_revision():
                self._record_query(question, revision, False, len(answer.get('evidence_gaps', [])))
                self.investigation_cache[cache_key] = deepcopy(answer)
                if len(self.investigation_cache) > 32:
                    self.investigation_cache.pop(next(iter(self.investigation_cache)))
            return answer

    def query_statistics(self) -> dict:
        with self.state_lock:
            repeated = [
                {'question': question, 'count': count}
                for question, count in sorted(self.query_stats['questions'].items(), key=lambda item: (-item[1], item[0]))
                if count > 1
            ][:10]
            return {
                'total': self.query_stats['total'],
                'cache_hits': self.query_stats['cache_hits'],
                'unique_questions': len(self.query_stats['questions']),
                'repeated_questions': repeated,
                'recent_queries': list(self.query_stats['recent']),
            }

    def clear_query_statistics(self) -> None:
        with self.state_lock:
            self.query_stats = {'total': 0, 'cache_hits': 0, 'questions': {}, 'recent': []}
            self.investigation_cache.clear()

    def _record_query(self, question: str, revision: str, cache_hit: bool, gap_count: int) -> None:
        self.query_stats['recent'].append({
            'question': question[:200],
            'state_revision': revision,
            'cache_hit': cache_hit,
            'evidence_gap_count': gap_count,
            'at': datetime.now(timezone.utc).isoformat(),
        })
        del self.query_stats['recent'][:-20]


def create_dashboard_server(
    events: list[EvidenceEvent],
    host: str = "127.0.0.1",
    port: int = 8787,
    project_path: str | None = None,
    confirmed_relations=(),
    review_history=(),
    fact_reviews=(),
    review_callback: ReviewCallback | None = None,
    refresh_callback: Callable[[], dict] | None = None,
    intake_status: dict | None = None,
    sample_mode: bool = False,
    rescan_callback: Callable[[], dict] | None = None,
    extraction_jobs=None,
    agent_inbox=None,
    reason_preview=None,
    workspace_root=None,
    project_scan_job=None,
    derived_context: DerivedContext | None = None,
    auto_doc_sync: Callable[[], dict | None] | None = None,
    auto_transcript_sync: Callable[[], dict | None] | None = None,
    pre_transcript_discover: Callable[[], None] | None = None,
    sidecar_internal_secret: str | None = None,
    activity_callback: Callable[[], None] | None = None,
    initial_cached_snapshot: dict | bytes | None = None,
) -> DashboardHTTPServer:
    return DashboardHTTPServer(
        (host, port),
        events,
        project_path,
        confirmed_relations,
        review_history,
        fact_reviews,
        review_callback,
        refresh_callback,
        intake_status,
        sample_mode,
        rescan_callback,
        extraction_jobs,
        agent_inbox,
        reason_preview,
        workspace_root,
        project_scan_job,
        derived_context,
        auto_doc_sync=auto_doc_sync,
        auto_transcript_sync=auto_transcript_sync,
        pre_transcript_discover=pre_transcript_discover,
        sidecar_internal_secret=sidecar_internal_secret,
        activity_callback=activity_callback,
        initial_cached_snapshot=initial_cached_snapshot,
    )


def run_dashboard(
    events: list[EvidenceEvent],
    project_path: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    confirmed_relations=(),
    review_history=(),
    fact_reviews=(),
    review_callback: ReviewCallback | None = None,
    refresh_callback: Callable[[], dict] | None = None,
    intake_status: dict | None = None,
    sample_mode: bool = False,
    rescan_callback: Callable[[], dict] | None = None,
    extraction_jobs=None,
    agent_inbox=None,
    reason_preview=None,
    workspace_root=None,
    project_scan_job=None,
    derived_context: DerivedContext | None = None,
    auto_doc_sync: Callable[[], dict | None] | None = None,
    open_browser: bool = False,
) -> None:
    server = create_dashboard_server(events, host, port, project_path, confirmed_relations, review_history, fact_reviews, review_callback, refresh_callback, intake_status, sample_mode, rescan_callback, extraction_jobs, agent_inbox, reason_preview, workspace_root, project_scan_job, derived_context, auto_doc_sync=auto_doc_sync)
    url = f"http://{host}:{server.server_address[1]}/"
    print(url, flush=True)
    browser_timer = None
    if open_browser and os.environ.get("COMPASS_NO_BROWSER", "").strip() != "1":
        def _open() -> None:
            try:
                webbrowser.open(url, new=2)
            except Exception:
                pass
        browser_timer = Timer(0.25, _open)
        browser_timer.daemon = True
        browser_timer.start()
    try:
        if extraction_jobs:
            extraction_jobs.start_scheduler()
        server.serve_forever()
    finally:
        if browser_timer is not None:
            browser_timer.cancel()
        server.server_close()
