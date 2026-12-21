from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .evidence_filters import (
    atomic_write_bytes,
    atomic_write_text,
    interprocess_file_lock,
    parse_iso_timestamp,
    path_lock,
)
from .evidence_store import EvidenceStore
from .models import EvidenceEvent, EvidenceRelation

_PURE_TOOL_KINDS = frozenset({"tool_call", "tool_result"})
_DEFAULT_WAL_COMPACT_BYTES = 4 * 1024 * 1024


def _wal_disabled() -> bool:
    return os.environ.get("COMPASS_DISABLE_WAL", "").strip().lower() in {"1", "true", "yes"}


def _wal_compact_bytes() -> int:
    raw = os.environ.get("COMPASS_WAL_COMPACT_BYTES", "").strip()
    if raw:
        try:
            return max(1024, int(raw))
        except ValueError:
            pass
    return _DEFAULT_WAL_COMPACT_BYTES


def _stat_pair(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _iter_jsonl_dicts(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    items: list[dict[str, Any]] = []
    last_idx = len(lines) - 1
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            if idx == last_idx:
                continue  # Crash-truncated tail line is safely ignored.
            raise ValueError(f"invalid ProjectCompass WAL record at line {idx + 1}: {path}") from None
        if not isinstance(obj, dict):
            raise ValueError(f"invalid ProjectCompass WAL object at line {idx + 1}: {path}")
        items.append(obj)
    return items


class ProjectWorkspace:
    """Local registry for projects scanned by ProjectCompass."""

    def __init__(self, workspace_root: str | Path, project_path: str | Path) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.project_path = Path(project_path).expanduser().resolve(strict=True)
        if not self.project_path.is_dir():
            raise NotADirectoryError(f"project path is not a directory: {self.project_path}")
        self.project_id = hashlib.sha1(str(self.project_path).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
        self.project_dir = self.workspace_root / "projects" / self.project_id
        self._known_ids_sig: Any = None
        self._known_ids: set[str] | None = None
        self._cold_offsets_sig: tuple[int, int] | None = None
        self._cold_offsets_cache: dict[str, tuple[int, int]] | None = None

    @property
    def state_path(self) -> Path:
        return self.project_dir / "state.json"

    @property
    def wal_path(self) -> Path:
        return self.project_dir / "events.wal.jsonl"

    @property
    def cold_tools_path(self) -> Path:
        return self.project_dir / "events.cold.tools.jsonl"

    @property
    def cold_offsets_path(self) -> Path:
        return self.project_dir / "cold_offsets.tsv"

    @property
    def registry_path(self) -> Path:
        return self.workspace_root / "registry.json"

    @classmethod
    def list_registered(cls, workspace_root: str | Path) -> list[dict[str, Any]]:
        """Return the persisted project discovery index in stable order."""
        registry_path = Path(workspace_root).expanduser().resolve() / "registry.json"
        with path_lock(registry_path):
            if not registry_path.exists():
                return []
            try:
                value = json.loads(registry_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid ProjectCompass registry: {registry_path}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"invalid ProjectCompass registry: {registry_path}")
            projects: list[dict[str, Any]] = []
            for project_id, item in value.items():
                if not isinstance(item, dict):
                    raise ValueError(f"invalid registry entry: {project_id}")
                required = {"project_id", "project_path", "project_name", "state_path", "saved_at"}
                if not required.issubset(item):
                    raise ValueError(f"invalid registry entry: {project_id}")
                if item["project_id"] != project_id:
                    raise ValueError(f"registry id mismatch: {project_id}")
                if not Path(item["project_path"]).is_dir() or not Path(item["state_path"]).is_file():
                    continue
                projects.append({key: item[key] for key in required})
            return sorted(projects, key=lambda item: (str(item["project_name"]).casefold(), str(item["project_id"])))

    def exists(self) -> bool:
        return self.state_path.is_file()

    @staticmethod
    def _wal_collision_identity(event: EvidenceEvent) -> tuple[str, str, str, str]:
        return (event.content, event.kind, event.author, event.session_id)

    def _collect_known_ids_locked(self) -> set[str]:
        sig = self.state_stat_signature()
        if self._known_ids is not None and self._known_ids_sig == sig:
            return self._known_ids
        known: set[str] = set()
        if self.state_path.is_file():
            raw = self._read_raw_state()
            for item in raw.get("events", []):
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    known.add(item["id"])
        known.update(self._read_cold_offsets().keys())
        for item in _iter_jsonl_dicts(self.wal_path):
            if isinstance(item.get("id"), str):
                known.add(item["id"])
        self._known_ids = known
        self._known_ids_sig = sig
        return known

    def _append_wal_locked(self, events: list[EvidenceEvent]) -> None:
        buf = "".join(
            json.dumps(ev.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
            for ev in events
        ).encode("utf-8")
        self.wal_path.parent.mkdir(parents=True, exist_ok=True)
        with self.wal_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size > 0:
                handle.seek(max(0, size - 4096))
                tail = handle.read()
                if not tail.endswith(b"\n"):
                    last_nl = tail.rfind(b"\n")
                    keep_len = (size - len(tail) + last_nl + 1) if last_nl != -1 else max(0, size - len(tail))
                    if last_nl == -1 and size > len(tail):
                        raw_prefix = self.wal_path.read_bytes()
                        prev_nl = raw_prefix.rfind(b"\n")
                        keep_len = prev_nl + 1 if prev_nl != -1 else 0
                    handle.truncate(keep_len)
                    handle.seek(0, os.SEEK_END)
            handle.write(buf)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass

    def _compact_wal_locked(self, metadata: dict[str, Any] | None = None) -> None:
        if not self.wal_path.is_file():
            return
        raw = self._read_raw_state()
        wal_dicts = _iter_jsonl_dicts(self.wal_path)
        if not wal_dicts:
            self.wal_path.unlink(missing_ok=True)
            return
        merged = self._dedupe_event_dicts([*raw["events"], *wal_dicts])
        raw["events"] = merged
        raw["saved_at"] = datetime.now(timezone.utc).isoformat()
        if metadata:
            raw["metadata"] = dict(metadata)
        self._write_state(raw)
        self.wal_path.unlink(missing_ok=True)
        self._known_ids_sig = None

    def save(self, events: list[EvidenceEvent], metadata: dict[str, Any] | None = None, *, complete_scan: bool = False) -> Path:
        saved_at = datetime.now(timezone.utc).isoformat()
        incoming = EvidenceStore(events).list()
        if not _wal_disabled() and not complete_scan and not metadata and incoming and self.exists() and self.registry_path.exists():
            with interprocess_file_lock(self.state_path):
                if self.exists():
                    known_ids = self._collect_known_ids_locked()
                    if not any(ev.id in known_ids for ev in incoming):
                        self._append_wal_locked(incoming)
                        known_ids.update(ev.id for ev in incoming)
                        self._known_ids_sig = self.state_stat_signature()
                        if self.wal_path.is_file() and self.wal_path.stat().st_size >= _wal_compact_bytes():
                            self._compact_wal_locked(metadata=metadata)
                        return self.state_path
        # Acquire registry_path before state_path everywhere to keep multi-lock ordering acyclic.
        with interprocess_file_lock(self.registry_path), interprocess_file_lock(self.state_path):
            previous = self._read_raw_state() if self.exists() else None
            cold_ids = set(self._read_cold_offsets().keys())
            hot_and_wal = (
                self._dedupe_event_dicts([*previous["events"], *_iter_jsonl_dicts(self.wal_path)])
                if previous is not None
                else []
            )
            merged = EvidenceStore([EvidenceEvent.from_dict(value) for value in hot_and_wal])
            known = {event.id: event for event in merged.list()}
            current_files = {}
            for event in merged.list():
                if event.kind == "file_snapshot":
                    current_files[event.metadata.get("source_ref")] = event.id
                elif event.kind == "file_observation":
                    current_files[event.metadata.get("source_ref")] = event.metadata.get("source_id")
                elif event.kind == 'file_unavailable':
                    current_files[event.metadata.get('source_ref')] = None
            cold_hits: dict[str, EvidenceEvent] = {}
            for event in incoming:
                existing = known.get(event.id)
                if existing is None and event.id in cold_ids:
                    existing = cold_hits.get(event.id) or self._read_cold_event_locked(event.id)
                    if existing is not None:
                        cold_hits[event.id] = existing
                if existing is not None:
                    if self._wal_collision_identity(existing) != self._wal_collision_identity(event):
                        raise ValueError(f"evidence id already exists with different content: {event.id}")
                    source_ref = event.metadata.get("source_ref")
                    if event.kind == "file_snapshot" and current_files.get(source_ref) != event.id:
                        digest = hashlib.sha256(f"{saved_at}:{source_ref}:{event.id}".encode()).hexdigest()[:24]
                        merged.append(EvidenceEvent(f"observation-{digest}", "project-scan", "scanner", "file_observation", "",
                            parse_iso_timestamp(saved_at), {"source_ref": source_ref, "source_id": event.id}))
                        current_files[source_ref] = event.id
                    continue
                merged.append(event)
                known[event.id] = event
                if event.kind == "file_snapshot":
                    current_files[event.metadata.get("source_ref")] = event.id
            if complete_scan:
                present = {event.metadata.get('source_ref') for event in incoming if event.kind == 'file_snapshot'}
                for source_ref, source_id in current_files.items():
                    if source_id and source_ref not in present:
                        digest = hashlib.sha256(f'{saved_at}:{source_ref}:unavailable'.encode()).hexdigest()[:24]
                        merged.append(EvidenceEvent(f'unavailable-{digest}', 'project-scan', 'scanner', 'file_unavailable',
                            f'File not available in the latest complete scan: {source_ref}', parse_iso_timestamp(saved_at),
                            {'source_ref': source_ref, 'source_id': source_id, 'reason': 'not_present_in_complete_scan'}))
            record = {
                "schema_version": 1,
                "project_id": self.project_id,
                "project_path": str(self.project_path),
                "saved_at": saved_at,
                "metadata": dict(metadata or {}),
                "events": [event.to_dict() for event in merged.list()],
            }
            if previous is not None:
                record["confirmed_relations"] = list(previous.get("confirmed_relations", []))
                record["review_history"] = list(previous.get("review_history", []))
                record["fact_reviews"] = list(previous.get("fact_reviews", []))
            # Serialize the canonical state before publishing the registry so malformed
            # payloads never leave registry.json ahead of persisted state.
            state_json = json.dumps(record, ensure_ascii=False, indent=2)
            registry = self._read_registry()
            registry[self.project_id] = {
                "project_id": self.project_id,
                "project_path": str(self.project_path),
                "project_name": self.project_path.name or str(self.project_path),
                "state_path": str(self.state_path),
                "saved_at": saved_at,
            }
            atomic_write_text(self.registry_path, json.dumps(registry, ensure_ascii=False, indent=2))
            self._write_state(state_json)
            if self.wal_path.is_file():
                self.wal_path.unlink(missing_ok=True)
            self._known_ids_sig = None
            return self.state_path

    def load(self) -> list[EvidenceEvent]:
        with path_lock(self.state_path):
            record = self._read_state()
            return EvidenceStore([EvidenceEvent.from_dict(value) for value in record["events"]]).list()

    def metadata(self) -> dict[str, Any]:
        with path_lock(self.state_path):
            record = self._read_state()
            return {
                "project_id": record.get("project_id"),
                "project_path": record.get("project_path"),
                "project_name": self.project_path.name or str(self.project_path),
                "saved_at": record.get("saved_at"),
            }

    @staticmethod
    def _merge_unique_dicts(existing: list[dict[str, Any]], incoming: list[dict[str, Any]], key_fn) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        seen: set[Any] = set()
        for item in [*(existing or []), *(incoming or [])]:
            copy_item = dict(item)
            key = key_fn(copy_item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(copy_item)
        return merged

    def state_stat_signature(self) -> tuple[int, int, int, int, int, int] | None:
        state_sig = _stat_pair(self.state_path)
        if state_sig is None:
            return None
        wal_sig = _stat_pair(self.wal_path) or (0, 0)
        cold_sig = _stat_pair(self.cold_tools_path) or (0, 0)
        return (state_sig[0], state_sig[1], wal_sig[0], wal_sig[1], cold_sig[0], cold_sig[1])

    def merge_and_save_review_state(
        self,
        confirmed_relations: list[EvidenceRelation],
        review_history: list[dict[str, Any]],
        fact_reviews: list[dict[str, Any]] | None = None,
    ) -> tuple[list[EvidenceRelation], list[dict[str, Any]], list[dict[str, Any]]]:
        """Merge append-only review state with concurrent disk updates and persist atomically."""
        with interprocess_file_lock(self.state_path):
            record = self._read_raw_state()
            existing_rel = [EvidenceRelation.from_dict(value) for value in record.get("confirmed_relations", [])]
            merged_rel: list[EvidenceRelation] = []
            seen_rel_ids: set[str] = set()
            for rel in [*existing_rel, *confirmed_relations]:
                if rel.id in seen_rel_ids:
                    continue
                seen_rel_ids.add(rel.id)
                merged_rel.append(rel)

            merged_history = self._merge_unique_dicts(
                list(record.get("review_history", [])),
                [dict(item) for item in review_history],
                lambda item: (
                    str(item.get("action") or ""),
                    str(item.get("fact_id") or ""),
                    str(item.get("relation_id") or ""),
                    str(item.get("reviewer") or ""),
                    str(item.get("observed_at") or ""),
                ),
            )
            merged_fact_reviews = self._merge_unique_dicts(
                list(record.get("fact_reviews", [])),
                [dict(item) for item in (fact_reviews or [])],
                lambda item: (
                    str(item.get("fact_id") or ""),
                    str(item.get("action") or ""),
                    str(item.get("reviewer") or ""),
                    str(item.get("observed_at") or ""),
                ),
            )
            record["confirmed_relations"] = [relation.to_dict() for relation in merged_rel]
            record["review_history"] = merged_history
            record["fact_reviews"] = merged_fact_reviews
            self._write_state(record)
            return merged_rel, merged_history, merged_fact_reviews

    def save_review_state(
        self,
        confirmed_relations: list[EvidenceRelation],
        review_history: list[dict[str, Any]],
        fact_reviews: list[dict[str, Any]] | None = None,
        *,
        merge_existing: bool = False,
    ) -> Path:
        if merge_existing:
            self.merge_and_save_review_state(confirmed_relations, review_history, fact_reviews)
            return self.state_path
        with interprocess_file_lock(self.state_path):
            record = self._read_raw_state()
            record["confirmed_relations"] = [relation.to_dict() for relation in confirmed_relations]
            record["review_history"] = [dict(item) for item in review_history]
            record["fact_reviews"] = [dict(item) for item in (fact_reviews or [])]
            self._write_state(record)
            return self.state_path

    def _parse_review_state(
        self, record: dict[str, Any]
    ) -> tuple[list[EvidenceRelation], list[dict[str, Any]], list[dict[str, Any]]]:
        raw_relations = record.get("confirmed_relations", [])
        raw_history = record.get("review_history", [])
        raw_fact_reviews = record.get("fact_reviews", [])
        if not isinstance(raw_relations, list) or not isinstance(raw_history, list) or not isinstance(raw_fact_reviews, list):
            raise ValueError(f"invalid ProjectCompass review state: {self.state_path}")
        return (
            [EvidenceRelation.from_dict(value) for value in raw_relations],
            [dict(item) for item in raw_history],
            [dict(item) for item in raw_fact_reviews],
        )

    def load_review_state(self) -> tuple[list[EvidenceRelation], list[dict[str, Any]], list[dict[str, Any]]]:
        with path_lock(self.state_path):
            return self._parse_review_state(self._read_state())

    def load_full_state(
        self,
    ) -> tuple[list[EvidenceEvent], list[EvidenceRelation], list[dict[str, Any]], list[dict[str, Any]]]:
        """Load events and review state in a single path_lock and single JSON read."""
        with path_lock(self.state_path):
            record = self._read_state()
            events = EvidenceStore([EvidenceEvent.from_dict(value) for value in record["events"]]).list()
            confirmed_relations, review_history, fact_reviews = self._parse_review_state(record)
            return events, confirmed_relations, review_history, fact_reviews

    @staticmethod
    def _dedupe_event_dicts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        deduped: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            eid = item.get("id")
            if isinstance(eid, str) and eid in seen:
                continue
            if isinstance(eid, str):
                seen.add(eid)
            deduped.append(item)
        return deduped

    def _read_cold_offsets(self) -> dict[str, tuple[int, int]]:
        sig = _stat_pair(self.cold_offsets_path)
        if sig is None:
            self._cold_offsets_sig = None
            self._cold_offsets_cache = None
            return {}
        if self._cold_offsets_cache is not None and self._cold_offsets_sig == sig:
            return self._cold_offsets_cache
        offsets: dict[str, tuple[int, int]] = {}
        for line in self.cold_offsets_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.rsplit("\t", 2)
            if len(parts) != 3:
                continue
            try:
                offsets[parts[0]] = (int(parts[1]), int(parts[2]))
            except ValueError:
                continue
        self._cold_offsets_sig = sig
        self._cold_offsets_cache = offsets
        return offsets

    def _read_cold_event_locked(self, event_id: str) -> EvidenceEvent | None:
        offsets = self._read_cold_offsets()
        span = offsets.get(event_id)
        if span is None or not self.cold_tools_path.is_file():
            return None
        offset, length = span
        with self.cold_tools_path.open("rb") as handle:
            handle.seek(offset)
            raw = handle.read(length)
        payload = json.loads(raw.decode("utf-8"))
        return EvidenceEvent.from_dict(payload)

    def load_event_by_id(self, event_id: str) -> EvidenceEvent | None:
        """O(1)-seek cold tool lookup with WAL and hot state.json fallback."""
        if not isinstance(event_id, str) or not event_id.strip():
            return None
        with path_lock(self.state_path):
            cold_ev = self._read_cold_event_locked(event_id)
            if cold_ev is not None:
                return cold_ev
            if self.wal_path.is_file():
                needle_a = f'"id":"{event_id}"'
                needle_b = f'"id": "{event_id}"'
                for line in self.wal_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if needle_a not in line and needle_b not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and obj.get("id") == event_id:
                        return EvidenceEvent.from_dict(obj)
            if not self.exists():
                return None
            raw = self._read_raw_state()
            for item in raw.get("events", []):
                if isinstance(item, dict) and item.get("id") == event_id:
                    return EvidenceEvent.from_dict(item)
            return None

    def compact_cold_tools(self, *, keep_recent_tools: int = 240) -> dict[str, int]:
        """Page historical pure tool logs out of state.json into seek-indexed cold JSONL."""
        keep_n = max(0, int(keep_recent_tools))
        with interprocess_file_lock(self.state_path):
            if not self.exists():
                return {"hot_count": 0, "cold_count": 0}
            raw = self._read_raw_state()
            all_dicts = self._dedupe_event_dicts(
                [*_iter_jsonl_dicts(self.cold_tools_path), *raw["events"], *_iter_jsonl_dicts(self.wal_path)]
            )
            pure_tool_indices = [
                idx
                for idx, item in enumerate(all_dicts)
                if item.get("kind") in _PURE_TOOL_KINDS
                and not (isinstance(item.get("metadata"), dict) and item["metadata"].get("facts"))
            ]
            cold_cutoff = max(0, len(pure_tool_indices) - keep_n)
            cold_index_set = set(pure_tool_indices[:cold_cutoff])
            cold_items = [all_dicts[idx] for idx in sorted(cold_index_set)]
            hot_items = [item for idx, item in enumerate(all_dicts) if idx not in cold_index_set]

            cold_buf = bytearray()
            offset_lines: list[str] = []
            for item in cold_items:
                line_bytes = (json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                offset = len(cold_buf)
                cold_buf.extend(line_bytes)
                offset_lines.append(f"{item['id']}\t{offset}\t{len(line_bytes)}")

            if cold_items:
                atomic_write_bytes(self.cold_tools_path, bytes(cold_buf))
                atomic_write_text(self.cold_offsets_path, "\n".join(offset_lines) + "\n")
            else:
                self.cold_tools_path.unlink(missing_ok=True)
                self.cold_offsets_path.unlink(missing_ok=True)

            raw["events"] = hot_items
            raw["saved_at"] = datetime.now(timezone.utc).isoformat()
            self._write_state(raw)
            self.wal_path.unlink(missing_ok=True)
            self._known_ids_sig = None
            return {"hot_count": len(hot_items), "cold_count": len(cold_items)}

    def checkpoint_to_state_json(self) -> Path:
        """Fold cold tool tier and WAL back into a single self-contained state.json."""
        with interprocess_file_lock(self.state_path):
            record = self._read_state()
            record["saved_at"] = datetime.now(timezone.utc).isoformat()
            self._write_state(record)
            self.wal_path.unlink(missing_ok=True)
            self.cold_tools_path.unlink(missing_ok=True)
            self.cold_offsets_path.unlink(missing_ok=True)
            self._known_ids_sig = None
            return self.state_path

    def _read_raw_state(self) -> dict[str, Any]:
        if not self.exists():
            raise FileNotFoundError(
                f"no saved ProjectCompass state for {self.project_path}; run --scan first"
            )
        record = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or not isinstance(record.get("events"), list):
            raise ValueError(f"invalid ProjectCompass state: {self.state_path}")
        if record.get("project_id") != self.project_id:
            raise ValueError(f"state belongs to a different project: {self.state_path}")
        return record

    def _read_state(self) -> dict[str, Any]:
        record = self._read_raw_state()
        if self.cold_tools_path.is_file() or self.wal_path.is_file():
            cold_dicts = _iter_jsonl_dicts(self.cold_tools_path)
            wal_dicts = _iter_jsonl_dicts(self.wal_path)
            record["events"] = self._dedupe_event_dicts([*cold_dicts, *record["events"], *wal_dicts])
        return record

    def _write_state(self, record: dict[str, Any] | str) -> None:
        payload = record if isinstance(record, str) else json.dumps(record, ensure_ascii=False, indent=2)
        atomic_write_text(self.state_path, payload)

    def _read_registry(self) -> dict[str, Any]:
        if not self.registry_path.exists():
            return {}
        value = json.loads(self.registry_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"invalid ProjectCompass registry: {self.registry_path}")
        return value

    def compact_context(
        self,
        member_id: str,
        session_id: str,
        agent: str,
        *,
        since_etag: str | None = None,
        focus_files: list[str] | tuple[str, ...] | None = None,
        derived_context: Any = None,
    ) -> dict[str, Any]:
        """Produce an Inline & Spill compact context from local persisted state."""
        from .dashboard import build_dashboard_state
        from .plugin_protocol import ProjectContext, build_compact_project_context
        from .team_templates import extract_priority_dispatches

        if self.exists():
            events, confirmed, history, fact_reviews = self.load_full_state()
        else:
            events, confirmed, history, fact_reviews = ([], [], [], [])
        state = build_dashboard_state(
            events,
            project_path=str(self.project_path),
            confirmed_relations=confirmed,
            review_history=history,
            fact_reviews=fact_reviews,
            derived_context=derived_context,
        )
        ctx = ProjectContext.for_project(self.project_path, member_id, session_id, agent)
        compact = build_compact_project_context(
            ctx,
            state,
            events,
            since_etag=since_etag,
            focus_files=focus_files,
            derived_context=derived_context,
        )
        dispatches = extract_priority_dispatches(events)
        compact["priority_dispatches"] = dispatches
        if isinstance(compact.get("inline"), dict):
            compact["inline"]["priority_dispatch_count"] = len(dispatches)
        return compact

