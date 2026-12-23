"""Git-tracked per-event task journal with a machine-local mirror, hybrid-logical-clock ordering, and bi-temporal replay."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .atomic import (
    atomic_write_bytes,
    atomic_write_json,
    canonical_bytes,
    digest,
    file_lock,
    load_json_file,
    loads_strict,
    now_utc_iso,
    parse_timestamp,
    sha256_bytes,
    validate_id,
    validate_sha256,
)
from .cache import StateCache
from .errors import BlockedError, DevStatusError, IntegrityError, RetryableError, ValidationError
from .git_ops import git_blob_sha1, head_tree_blobs, read_blob
from .journal_replay import (
    EVENT_KINDS,
    HUMAN_ONLY_EVENT_KINDS,
    JOURNAL_SCHEMA,
    MAX_EVENT_PATHS,
    ORIGINS,
    SNAPSHOT_INTERVAL,
    _apply_event_to_acc,
    _empty_accumulator,
    _finalize_view,
    validate_event_item,
)
from .policy import relative_to_root
from .store import ProjectStore, resolve_effective_control

__all__ = ["EVENT_KINDS", "JOURNAL_SCHEMA", "MAX_EVENT_PATHS", "ORIGINS", "SNAPSHOT_INTERVAL", "TaskJournal", "validate_event_item"]


def _timestamp_to_us(value: str) -> int:
    """Convert an ISO timestamp to integer microseconds since the epoch (keeps the fractional part)."""
    instant, digits = parse_timestamp(value)
    return int(instant.timestamp()) * 1_000_000 + int((digits + "000000")[:6])


def _branch_specific(env: Dict[str, Any], branch: Optional[str]) -> bool:
    """CHOOSE/DECIDE recorded on a different branch are working notes for that branch only."""
    return env["item"]["kind"] in ("CHOOSE", "DECIDE") and env.get("branch") not in (None, branch)


def _event_bytes(envelope: Dict[str, Any]) -> bytes:
    return canonical_bytes(envelope) + b"\n"


class TaskJournal:
    """Git-tracked task journal stored as one immutable file per event.

    * `.devstatus/tasks/<ID>/journal/<event_id>.json` is committed with the code. Distinct events never share a
      file, so merges (including squash merges) never conflict, and failed attempts follow the task across
      branches, teammates, and cloud agents.
    * `<git-common-dir>/devstatus/journal-events/<ID>/` mirrors every event written on this machine. Reads take
      the union of checkout and mirror, so sibling worktrees see each other's events before anything is
      committed, a checkout of an older branch never hides a LIMIT, and an edited or deleted copy of a local
      event is restored from the mirror (and reported) instead of silently changing history.
    * Events are ordered by a hybrid logical clock (`hlc`); `at` stays the writer's real wall-clock time, so a
      teammate's skewed clock cannot future-date local events.
    """

    def __init__(self, store: ProjectStore, task_id: str) -> None:
        self.store = store
        self.task_id = validate_id(task_id, "task_id")
        self.folder = store.journal_dir(self.task_id)
        self.mirror = store.journal_mirror_dir(self.task_id)
        self.writer = "" if store.read_only else store.journal_writer_id
        self.snapshot_path = store.journal_cache_dir(self.task_id) / "snapshot.json"
        self.lock_path = store.runtime_dir / "locks" / f"journal-{self.task_id}.lock"
        self.legacy_events_path = store.legacy_journal_dir(self.task_id) / "events.jsonl"

    # -- storage ---------------------------------------------------------------------------

    def _parse_event_file(self, path: Path, raw: bytes, *, foreign: bool = False) -> Dict[str, Any]:
        """Parse one event file. `foreign` marks a file that did not come from this machine's mirror."""
        env = loads_strict(raw)
        item = env.get("item") if isinstance(env, dict) else None
        if (
            not isinstance(env, dict)
            or env.get("schema") != JOURNAL_SCHEMA
            or env.get("task_id") != self.task_id
            or not isinstance(item, dict)
            or item.get("id") != path.stem
            or env.get("origin") not in ORIGINS
            or type(env.get("hlc")) is not int
            or env["hlc"] < 0
        ):
            raise IntegrityError("INVALID_EVENT_FILE", f"Journal event file {path.name} is malformed for '{self.task_id}'.")
        parse_timestamp(str(env.get("at")))
        if foreign:
            # Files that arrive through Git are untrusted input. Event IDs are lowercase file names, so a
            # look-alike ID cannot shadow a local event, and every field is normalized, so a wrong type
            # reaches the reducer as a reported warning instead of a crash.
            if path.stem != path.stem.lower():
                raise IntegrityError("INVALID_EVENT_FILE", f"Journal event file {path.name} must have a lowercase name.")
            item = {**validate_event_item(item), **({"redacted": True} if item.get("redacted") is True else {})}
            env = {**env, "item": item}
        return {**env, "sha256": sha256_bytes(raw.rstrip(b"\n"))}

    def _load_dir(self, folder: Path) -> Dict[str, Tuple[Path, bytes]]:
        if not folder.is_dir():
            return {}
        return {p.stem: (p, p.read_bytes()) for p in folder.iterdir() if p.suffix == ".json" and p.is_file()}

    def _read_verified_events(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
        """Union of this checkout's event files and the machine-local mirror, ordered by hybrid logical clock."""
        warnings: List[Dict[str, str]] = []
        merged: Dict[str, Dict[str, Any]] = {}
        mirror_raw: Dict[str, bytes] = {}
        for ev_id, (path, raw) in self._load_dir(self.mirror).items():
            merged[ev_id] = self._parse_event_file(path, raw)  # mirror is protected local state: corruption is fatal
            mirror_raw[ev_id] = raw
        committed = self._committed_blobs()
        checkout = self._load_dir(self.folder)
        for ev_id, (path, raw) in checkout.items():
            if ev_id in mirror_raw:
                if raw != mirror_raw[ev_id]:
                    warnings.append({"id": ev_id, "code": "EDITED_COPY_RESTORED"})
                continue
            try:
                env = self._parse_event_file(path, raw, foreign=True)
            except DevStatusError as exc:
                warnings.append({"id": ev_id, "code": exc.code})
                continue
            if env["item"]["kind"] in HUMAN_ONLY_EVENT_KINDS and committed.get(path.name) != git_blob_sha1(raw):
                # Owner controls not written on this machine count only once committed: a file dropped into the
                # checkout (e.g. via `git apply`) must not lift a LIMIT.
                warnings.append({"id": ev_id, "code": "UNCOMMITTED_OWNER_EVENT_IGNORED"})
                continue
            merged[ev_id] = env
        self._restore_committed_limits(merged, mirror_raw, checkout, committed, warnings)
        if self.store.read_only and self.legacy_events_path.is_file():
            for legacy in self._legacy_events():
                raw_legacy = _event_bytes(legacy)
                merged.setdefault(legacy["item"]["id"], {**legacy, "sha256": sha256_bytes(raw_legacy.rstrip(b"\n"))})
        branch = self.store.current_branch
        checkout_ids = self._checkout_ids()
        for ev_id in [k for k, e in merged.items() if k not in checkout_ids and _branch_specific(e, branch)]:
            # Working choices/decisions from another branch (possibly deleted) stay local and are not applied.
            del merged[ev_id]
        revoked = {e["item"]["ref"] for e in merged.values() if e["item"]["kind"] == "REVOKE"}
        for ev_id in revoked & merged.keys():
            # A REVOKE pulled from another machine: this machine's mirror still holds the original text.
            # Never hand it on; `append` rewrites the stored copies under the exclusive lock.
            if not merged[ev_id]["item"].get("redacted"):
                merged[ev_id] = {**self._redacted(merged[ev_id]), "sha256": merged[ev_id]["sha256"]}
        warnings = [w for w in warnings if not (w["code"] == "EDITED_COPY_RESTORED" and w["id"] in revoked)]
        events = sorted(merged.values(), key=lambda e: (e["hlc"], e["item"]["id"]))
        for n, env in enumerate(events, 1):
            env["n"] = n
        return events, warnings

    def _restore_committed_limits(
        self,
        merged: Dict[str, Dict[str, Any]],
        mirror_raw: Dict[str, bytes],
        checkout: Dict[str, Tuple[Path, bytes]],
        committed: Dict[str, str],
        warnings: List[Dict[str, str]],
    ) -> None:
        """A LIMIT committed at HEAD stays in force whatever happens to its working copy.

        Deleting or editing the checkout file of a limit written on another machine must not lift it, so the
        committed blob is authoritative. Lifting a limit takes a WITHDRAW, which itself counts only once committed.
        """
        info = self.store.git_info
        if info is None:
            return
        for name, blob_id in committed.items():
            ev_id = name[:-5] if name.endswith(".json") else ""
            if not ev_id or ev_id in mirror_raw:
                continue
            if ev_id in checkout and git_blob_sha1(checkout[ev_id][1]) == blob_id:
                continue
            raw = read_blob(info.toplevel, blob_id)
            if raw is None:
                continue
            try:
                env = self._parse_event_file(self.folder / name, raw, foreign=True)
            except DevStatusError:
                continue
            if env["item"]["kind"] == "LIMIT":
                merged[ev_id] = env
                warnings.append({"id": ev_id, "code": "LIMIT_RESTORED_FROM_HEAD"})

    def _checkout_ids(self) -> Set[str]:
        if not self.folder.is_dir():
            return set()
        return {p.stem for p in self.folder.iterdir() if p.suffix == ".json"}

    def _committed_blobs(self) -> Dict[str, str]:
        info = self.store.git_info
        # By file identity: a checkout opened under another spelling still has its committed owner events.
        rel = relative_to_root(self.folder, info.toplevel) if info is not None else None
        if info is None or rel is None:
            return {}
        return head_tree_blobs(info.toplevel, rel.as_posix())

    def _write_event(self, envelope: Dict[str, Any]) -> bytes:
        raw = _event_bytes(envelope)
        name = f"{envelope['item']['id']}.json"
        atomic_write_bytes(self.folder / name, raw, mode=0o644)
        atomic_write_bytes(self.mirror / name, raw, mode=0o600)
        return raw

    def _sync_own_copies(self, events: List[Dict[str, Any]]) -> None:
        """Rewrite this worktree's own events in the checkout from the mirror if they were deleted or edited.

        Only events recorded on the current branch (or before branches were recorded) are written back, so
        notes from a deleted spike branch are not copied into main.
        """
        branch = self.store.current_branch
        for env in events:
            if env.get("writer") != self.writer or env.get("branch") not in (None, branch):
                continue
            name = f"{env['item']['id']}.json"
            mirror_copy = self.mirror / name
            if not mirror_copy.is_file():
                continue
            data = mirror_copy.read_bytes()
            target = self.folder / name
            if not target.is_file() or target.read_bytes() != data:
                atomic_write_bytes(target, data, mode=0o644)

    @staticmethod
    def _redacted(target: Dict[str, Any]) -> Dict[str, Any]:
        """The event with its text and evidence removed, as stored after a REVOKE."""
        item = {
            k: v for k, v in target["item"].items() if k in ("id", "kind", "object", "actor", "ref", "outcome", "action")
        }
        item.update(text="[REDACTED BY REVOKE]", redacted=True)
        stub = {k: v for k, v in target.items() if k not in ("n", "sha256")}
        stub["item"] = item
        return stub

    def _scrub_pending_revokes(self, events: List[Dict[str, Any]]) -> None:
        """Redact this machine's copies of events that were revoked on another machine before any write-back."""
        for env in events:
            if env["item"]["kind"] != "REVOKE":
                continue
            stored = self.mirror / f"{env['item']['ref']}.json"
            if stored.is_file() and not loads_strict(stored.read_bytes())["item"].get("redacted"):
                self._scrub_revoked(events, env["item"]["ref"])

    def _scrub_revoked(self, events: List[Dict[str, Any]], target_id: str) -> bool:
        """Replace the revoked event's stored copies with a redacted stub so the text is not committed."""
        target = next((e for e in events if e["item"]["id"] == target_id), None)
        if target is None:
            return False
        raw = _event_bytes(self._redacted(target))
        name = f"{target_id}.json"
        atomic_write_bytes(self.mirror / name, raw, mode=0o600)
        if (self.folder / name).is_file() or target.get("writer") == self.writer:
            atomic_write_bytes(self.folder / name, raw, mode=0o644)
        return True

    def _migrate_legacy_journal(self) -> None:
        """Convert a pre-0.3 machine-local events.jsonl into per-event files. Idempotent if interrupted."""
        if not self.legacy_events_path.is_file():
            return
        for env in self._legacy_events():
            self._write_event(env)
        self.legacy_events_path.rename(self.legacy_events_path.with_name("events.jsonl.migrated"))

    def _legacy_events(self) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        raw_lines = [ln for ln in self.legacy_events_path.read_bytes().splitlines() if ln.strip()]
        prev_hlc = -1
        for idx, raw_line in enumerate(raw_lines, 1):
            old = loads_strict(raw_line)
            if not isinstance(old, dict) or not isinstance(old.get("item"), dict) or not isinstance(old.get("at"), str):
                raise IntegrityError("INVALID_LEGACY_JOURNAL", f"Cannot migrate legacy journal line #{idx}.")
            prev_hlc = max(prev_hlc + 1, _timestamp_to_us(old["at"]) * 1000)
            env = {
                "schema": JOURNAL_SCHEMA,
                "task_id": self.task_id,
                # Fixed writer keeps the converted bytes identical whichever worktree resumes an interrupted run.
                "writer": "w-legacy",
                "hlc": prev_hlc,
                "at": old["at"],
                "origin": old.get("origin", "AGENT"),
                "workspace_sha256": old.get("workspace_sha256"),
                "item": validate_event_item(old["item"]),
            }
            events.append(env)
        return events

    # -- replay ----------------------------------------------------------------------------

    @staticmethod
    def _prefix_digest(events: List[Dict[str, Any]], count: int) -> str:
        return digest([e["sha256"] for e in events[:count]])

    def _replay_with_snapshot(
        self,
        events: List[Dict[str, Any]],
        *,
        as_of: Optional[str] = None,
        known_at: Optional[str] = None,
        current_workspace_sha256: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        now = now_utc_iso()
        when_key = parse_timestamp(as_of or now)
        known_key = parse_timestamp(known_at) if known_at else None

        path = self.store.task_file(self.task_id)
        ctrl = load_json_file(path)[0]["control"] if path.is_file() else {}
        control = resolve_effective_control(self.store, self.task_id, ctrl)
        rounds = [t for t in control.get("reopened_at", []) if parse_timestamp(t) <= when_key
                  and (known_key is None or parse_timestamp(t) <= known_key)]
        acc = _empty_accumulator()
        start_idx = 0

        if as_of is None and known_at is None and self.snapshot_path.is_file() and events:
            try:
                snap, _ = load_json_file(self.snapshot_path)
                s_count = snap.get("count")
                if (
                    isinstance(s_count, int)
                    and 0 < s_count <= len(events)
                    and snap.get("prefix_digest") == self._prefix_digest(events, s_count)
                    and not snap.get("has_scheduled", False)
                    and snap.get("rounds") == rounds
                    and isinstance(snap.get("accumulator"), dict)
                ):
                    acc = copy.deepcopy(snap["accumulator"])
                    acc.setdefault("conflicts", [])
                    start_idx = s_count
            except IntegrityError:
                acc = _empty_accumulator()
                start_idx = 0

        acc["rounds"] = rounds
        for ev in events[start_idx:]:
            try:
                _apply_event_to_acc(acc, ev, when_key=when_key, known_key=known_key)
            except DevStatusError as exc:
                # Events from different machines can clash after a merge (e.g. two parallel STARTs).
                # Keep the journal readable and surface the clash instead of failing every read.
                acc["conflicts"].append({"id": ev["item"]["id"], "writer": str(ev.get("writer")), "code": exc.code})

        state = _finalize_view(
            acc,
            events,
            when_key=when_key,
            current_workspace_sha256=current_workspace_sha256,
        )
        return state, acc

    def _compute_cursor(self, head: Optional[str], state: Dict[str, Any]) -> str:
        stable_projection = {
            "round": state["round"],
            "choices": state["choices"],
            "decisions": state["decisions"],
            "limits": state["limits"],
            "pending": state["pending"],
            "count": len(state["history"]),
        }
        return digest(["cursor/3", self.task_id, head, stable_projection])

    def _view(
        self,
        events: List[Dict[str, Any]],
        state: Dict[str, Any],
        warnings: List[Dict[str, str]],
        **extra: Any,
    ) -> Dict[str, Any]:
        head = events[-1]["sha256"] if events else None
        state["integrity_warnings"] = warnings
        return {
            "schema": JOURNAL_SCHEMA,
            "task_id": self.task_id,
            "count": len(events),
            "head": head,
            "cursor": self._compute_cursor(head, state),
            **extra,
            "state": state,
        }

    def show(
        self,
        *,
        as_of: Optional[str] = None,
        known_at: Optional[str] = None,
        current_workspace_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.store.read_only and self.legacy_events_path.is_file():
            with file_lock(self.lock_path, exclusive=True):
                self._migrate_legacy_journal()

        with file_lock(self.lock_path, exclusive=False, read_only=self.store.read_only):
            events, warnings = self._read_verified_events()
            state, _ = self._replay_with_snapshot(
                events,
                as_of=as_of,
                known_at=known_at,
                current_workspace_sha256=current_workspace_sha256,
            )

        if events and not self.store.read_only and as_of is None and known_at is None:
            with StateCache(self.store.cache_db) as cache:
                cache.sync_journal_events(self.task_id, events)

        return self._view(events, state, warnings)

    def append(
        self,
        item: Dict[str, Any],
        *,
        origin: str = "AGENT",
        cursor: Optional[str] = None,
        workspace_sha256: Optional[str] = None,
        force_snapshot: bool = False,
    ) -> Dict[str, Any]:
        """Validate and append one event file; an optional cursor enforces optimistic concurrency."""
        if self.store.read_only:
            raise BlockedError("READ_ONLY", "A read-only handoff cannot write events.")
        if origin not in ORIGINS:
            raise ValidationError("INVALID_ORIGIN", f"Origin must be one of {sorted(ORIGINS)}.")
        if workspace_sha256 is not None:
            validate_sha256(workspace_sha256, "workspace_sha256")
        normalized = validate_event_item(item)

        with file_lock(self.lock_path, exclusive=True):
            self._migrate_legacy_journal()
            events, warnings = self._read_verified_events()

            for existing in events:
                if existing["item"]["id"].casefold() == normalized["id"].casefold():
                    if existing["item"] == normalized and existing["origin"] == origin:
                        state, _ = self._replay_with_snapshot(events, current_workspace_sha256=workspace_sha256)
                        return self._view(events, state, warnings, write="ALREADY_RECORDED", event=existing)
                    raise ValidationError(
                        "EVENT_ID_REUSED",
                        f"Event ID '{normalized['id']}' already exists with different content.",
                    )

            before_state, acc = self._replay_with_snapshot(events, current_workspace_sha256=workspace_sha256)
            before_cursor = self._compute_cursor(events[-1]["sha256"] if events else None, before_state)
            if cursor is not None and cursor != before_cursor:
                raise RetryableError(
                    "CURSOR_MISMATCH",
                    "Task journal advanced concurrently; refresh task state and retry.",
                    details={"expected_cursor": before_cursor},
                )

            now = now_utc_iso()
            hlc = max(_timestamp_to_us(now) * 1000, (events[-1]["hlc"] + 1) if events else 0)
            envelope_to_write = {
                "schema": JOURNAL_SCHEMA,
                "task_id": self.task_id,
                "writer": self.writer,
                "branch": self.store.current_branch,
                "hlc": hlc,
                "at": now,
                "origin": origin,
                "workspace_sha256": workspace_sha256,
                "item": normalized,
            }

            trial_acc = copy.deepcopy(acc) if acc is not None else _empty_accumulator()
            raw = _event_bytes(envelope_to_write)
            actual_sha = sha256_bytes(raw.rstrip(b"\n"))
            committed_env = {**envelope_to_write, "n": len(events) + 1, "sha256": actual_sha}
            _apply_event_to_acc(trial_acc, committed_env, when_key=parse_timestamp(now), known_key=None)

            self._scrub_pending_revokes(events)
            self._sync_own_copies(events)
            self._write_event(envelope_to_write)
            events.append(committed_env)
            scrubbed = normalized["kind"] == "REVOKE" and self._scrub_revoked(events, normalized["ref"])

            if force_snapshot or (len(events) % SNAPSHOT_INTERVAL == 0):
                atomic_write_json(
                    self.snapshot_path,
                    {
                        "task_id": self.task_id,
                        "count": len(events),
                        "prefix_digest": self._prefix_digest(events, len(events)),
                        "has_scheduled": bool(trial_acc["scheduled"] or trial_acc.get("has_future")),
                        "accumulator": trial_acc,
                        "rounds": trial_acc["rounds"],
                    },
                    pretty=False,
                    mode=0o600,
                )

            after_state = _finalize_view(
                trial_acc,
                events,
                when_key=parse_timestamp(now),
                current_workspace_sha256=workspace_sha256,
            )

        with StateCache(self.store.cache_db) as cache:
            cache.sync_journal_events(self.task_id, events)

        extra: Dict[str, Any] = {"write": "APPENDED", "event": committed_env}
        if scrubbed:
            extra["scrubbed"] = normalized["ref"]
        return self._view(events, after_state, warnings, **extra)
