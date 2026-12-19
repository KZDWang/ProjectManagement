"""Decoupled append-only JSONL task journal with periodic snapshots, external head anchor, and bi-temporal replay."""
from __future__ import annotations

import copy
from pathlib import Path
import secrets
from typing import Any, Dict, List, Optional, Set, Tuple

from .atomic import (
    append_jsonl_line,
    atomic_write_json,
    digest,
    file_lock,
    load_json_file,
    loads_strict,
    now_utc_iso,
    parse_timestamp,
    sha256_bytes,
    validate_id,
    validate_sha256,
    visible_text,
)
from .cache import StateCache
from .errors import BlockedError, IntegrityError, RetryableError, ValidationError
from .store import ProjectStore

JOURNAL_SCHEMA = "devstatus-work/2"
SNAPSHOT_INTERVAL = 50

EVENT_KINDS = frozenset(
    {
        "NOTE",
        "CHOOSE",
        "DECIDE",
        "LIMIT",
        "ATTEMPT",
        "START",
        "RESULT",
        "CHECK",
        "WITHDRAW",
        "UNDO",
        "REVOKE",
    }
)
OUTCOME_KINDS = {
    "ATTEMPT": frozenset({"PASS", "FAIL", "FAILED", "INTERRUPTED", "TRIED"}),
    "CHECK": frozenset({"PASS", "FAIL", "BLOCKED", "NOT_RUN"}),
    "RESULT": frozenset({"PASS", "FAIL", "FAILED", "BLOCKED", "INTERRUPTED", "NOT_RUN"}),
}
ORIGINS = frozenset({"HUMAN", "AGENT", "TOOL", "HOOK"})


def validate_event_item(item: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(item, dict):
        raise ValidationError("INVALID_EVENT", "Journal event item must be a JSON object.")
    kind = str(item.get("kind", "")).upper()
    if kind not in EVENT_KINDS:
        raise ValidationError("INVALID_EVENT_KIND", f"Unsupported event kind '{kind}'.")

    ev_id = validate_id(str(item.get("id") or f"{kind.lower()}-{secrets.token_hex(6)}"), "event_id")
    obj = validate_id(str(item.get("object") or "task"), "object")
    actor = validate_id(str(item.get("actor") or "agent"), "actor")
    text = str(item.get("text", "")).strip()
    if not visible_text(text):
        raise ValidationError("EMPTY_EVENT_TEXT", "Event 'text' must be non-empty visible text.")

    normalized: Dict[str, Any] = {
        "id": ev_id,
        "kind": kind,
        "object": obj,
        "actor": actor,
        "text": text,
    }

    if kind in ("WITHDRAW", "UNDO", "RESULT", "REVOKE"):
        ref = item.get("ref")
        if not ref:
            raise ValidationError("MISSING_EVENT_REF", f"Event kind '{kind}' requires a target 'ref' event ID.")
        normalized["ref"] = validate_id(str(ref), "ref")

    if kind in OUTCOME_KINDS:
        outcome = str(item.get("outcome", "")).upper()
        if outcome not in OUTCOME_KINDS[kind]:
            raise ValidationError(
                "INVALID_EVENT_OUTCOME",
                f"Outcome '{outcome}' invalid for {kind}; expected one of {sorted(OUTCOME_KINDS[kind])}.",
            )
        normalized["outcome"] = outcome

    if "evidence" in item and item["evidence"] is not None:
        normalized["evidence"] = str(item["evidence"])
    if "input" in item and item["input"] is not None:
        normalized["input"] = str(item["input"])
    elif kind == "START":
        normalized["input"] = text
    if "action" in item and item["action"] is not None:
        normalized["action"] = validate_id(str(item["action"]).lower(), "action")
    if "next_step" in item and item["next_step"] is not None and visible_text(str(item["next_step"])):
        normalized["next_step"] = str(item["next_step"]).strip()
    for ts_field in ("effective_at", "until"):
        if ts_field in item and item[ts_field] is not None:
            parse_timestamp(str(item[ts_field]))
            normalized[ts_field] = str(item[ts_field])
    if "effective_at" in normalized and "until" in normalized:
        if parse_timestamp(normalized["until"]) <= parse_timestamp(normalized["effective_at"]):
            raise ValidationError("INVALID_INTERVAL", "Event 'until' must be strictly after 'effective_at'.")

    return normalized


def _empty_accumulator() -> Dict[str, Any]:
    return {
        "choices": {},
        "decisions": {},
        "limits": {},
        "attempts": {},
        "removed": {},
        "scheduled": {},
        "has_future": False,
        "rows": {},
        "order": [],
        "seen_ids": [],
        "latest_next_step": None,
    }


def _apply_event_to_acc(
    acc: Dict[str, Any],
    envelope: Dict[str, Any],
    *,
    when_key: Tuple[Any, str],
    known_key: Optional[Tuple[Any, str]],
) -> None:
    recorded_key = parse_timestamp(envelope["at"])
    if known_key is not None and recorded_key > known_key:
        return

    item = envelope["item"]
    ev_id = item["id"]
    canon_id = ev_id.casefold()
    if canon_id in acc["seen_ids"]:
        raise IntegrityError("DUPLICATE_EVENT_ID", f"Duplicate event ID '{ev_id}' in journal.")
    acc["seen_ids"].append(canon_id)

    kind = item["kind"]
    obj = item["object"]
    eff_str = item.get("effective_at", envelope["at"])
    eff_key = parse_timestamp(eff_str)
    until_str = item.get("until")

    if eff_key > when_key:
        # Mark accumulator as containing future-effective events so snapshot replay never drops them!
        acc["has_future"] = True
        if kind in ("LIMIT", "DECIDE"):
            acc["scheduled"][ev_id] = {
                "id": ev_id,
                "kind": kind,
                "object": obj,
                "action": item.get("action", "all"),
                "effective_at": eff_str,
            }
        return

    slot = f"{obj}:{item['action']}" if (kind == "LIMIT" and "action" in item) else obj

    if kind == "CHOOSE":
        acc["choices"][slot] = ev_id
    elif kind == "DECIDE":
        acc["decisions"][slot] = ev_id
    elif kind == "LIMIT":
        prior_lim_id = acc["limits"].get(slot)
        if prior_lim_id and prior_lim_id in acc["rows"]:
            prior_lim = acc["rows"][prior_lim_id]
            prior_until = prior_lim.get("until")
            # A permanent or still-active limit cannot be silently replaced by an expiring limit without WITHDRAW
            if not prior_until or parse_timestamp(prior_until) > eff_key:
                raise ValidationError(
                    "ACTIVE_LIMIT_EXISTS",
                    f"Active limit '{prior_lim_id}' already governs '{slot}'; WITHDRAW it before setting a new limit.",
                )
        acc["limits"][slot] = ev_id
    elif kind in ("WITHDRAW", "UNDO"):
        ref = item["ref"]
        if ref not in acc["rows"] and ref not in acc["scheduled"]:
            raise ValidationError("UNKNOWN_EVENT_REF", f"Cannot {kind.lower()} unknown event '{ref}'.")
        if ref in acc["scheduled"]:
            pk = acc["scheduled"][ref]["kind"]
            if kind == "UNDO":
                raise ValidationError("WRONG_UNDO_TARGET", "UNDO only applies to CHOOSE events.")
            del acc["scheduled"][ref]
            acc["removed"][ref] = ev_id
        else:
            target_row = acc["rows"][ref]
            pk = target_row["kind"]
            if kind == "UNDO" and pk != "CHOOSE":
                raise ValidationError("WRONG_UNDO_TARGET", "UNDO only applies to CHOOSE events.")
            if kind == "WITHDRAW" and pk not in ("DECIDE", "LIMIT"):
                raise ValidationError("WRONG_WITHDRAW_TARGET", "WITHDRAW only applies to DECIDE or LIMIT events.")
            group_name = {"CHOOSE": "choices", "DECIDE": "decisions", "LIMIT": "limits"}[pk]
            t_slot = (
                f"{target_row['object']}:{target_row['action']}"
                if (pk == "LIMIT" and "action" in target_row)
                else target_row["object"]
            )
            if acc[group_name].get(t_slot) == ref:
                del acc[group_name][t_slot]
            acc["removed"][ref] = ev_id
    elif kind == "REVOKE":
        ref = item["ref"]
        if ref not in acc["rows"]:
            raise ValidationError("UNKNOWN_EVENT_REF", f"Cannot revoke unknown event '{ref}'.")
        target_row = acc["rows"][ref]
        if target_row["kind"] in ("LIMIT", "WITHDRAW", "REVOKE"):
            raise ValidationError(
                "CANNOT_REVOKE_CONTROL",
                f"REVOKE redacts sensitive work data and cannot lift {target_row['kind']} controls; use WITHDRAW.",
            )
        # Release any unresolved START attempt so future STARTs on the same object do not deadlock
        if ref in acc["attempts"] and acc["attempts"][ref]["result"] is None:
            acc["attempts"][ref]["result"] = ev_id
            acc["attempts"][ref]["outcome"] = "REVOKED"
        if target_row.get("next_step") and acc["latest_next_step"] == target_row.get("next_step"):
            acc["latest_next_step"] = None
    elif kind == "START":
        action = item.get("action", "work")
        for _lim_slot, lim_id in list(acc["limits"].items()):
            lim_row = acc["rows"][lim_id]
            if lim_row["object"] in ("task", obj) and lim_row.get("action", "all") in ("all", action):
                lim_until = lim_row.get("until")
                if not lim_until or parse_timestamp(lim_until) > eff_key:
                    raise BlockedError(
                        "ATTEMPT_RESTRICTED",
                        f"Cannot start '{action}' on '{obj}': restricted by active limit '{lim_id}' ({lim_row['text']}).",
                    )
        for pend_id, att in acc["attempts"].items():
            if att["result"] is None and att["object"] == obj:
                raise BlockedError(
                    "UNRESOLVED_ATTEMPT",
                    f"Unresolved attempt '{pend_id}' already in progress on '{obj}'. Record its RESULT first.",
                )
        acc["attempts"][ev_id] = {
            "id": ev_id,
            "object": obj,
            "action": action,
            "started_at": envelope["at"],
            "workspace_sha256": envelope.get("workspace_sha256"),
            "result": None,
            "outcome": None,
        }
    elif kind == "RESULT":
        ref = item["ref"]
        att = acc["attempts"].get(ref)
        if not att or att["result"] is not None:
            raise ValidationError("UNKNOWN_ATTEMPT_REF", f"RESULT references unknown or already resolved attempt '{ref}'.")
        att["result"] = ev_id
        att["outcome"] = item["outcome"]

    if item.get("next_step"):
        acc["latest_next_step"] = item["next_step"]

    row = {
        **item,
        "n": envelope["n"],
        "at": envelope["at"],
        "effective_at": eff_str,
        "until": until_str,
        "origin": envelope["origin"],
        "workspace_sha256": envelope.get("workspace_sha256"),
        "sha256": envelope["sha256"],
    }
    acc["rows"][ev_id] = row
    acc["order"].append(ev_id)


def _finalize_view(
    acc: Dict[str, Any],
    all_events: List[Dict[str, Any]],
    *,
    when_key: Tuple[Any, str],
    current_workspace_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    revoked: Set[str] = {
        e["item"]["ref"]
        for e in all_events
        if e["item"].get("kind") == "REVOKE" and "ref" in e["item"]
    }

    history: List[Dict[str, Any]] = []
    choices = dict(acc["choices"])
    decisions = dict(acc["decisions"])
    limits = dict(acc["limits"])

    for ev_id in acc["order"]:
        row = dict(acc["rows"][ev_id])
        until_str = row.get("until")
        expired = until_str is not None and parse_timestamp(until_str) <= when_key
        is_revoked = ev_id in revoked or row.get("ref") in revoked
        withdrawn_by = acc["removed"].get(ev_id)

        active = not expired and not is_revoked and withdrawn_by is None
        if row["kind"] == "CHOOSE" and choices.get(row["object"]) != ev_id:
            active = False
        if row["kind"] == "DECIDE" and decisions.get(row["object"]) != ev_id:
            active = False
        if row["kind"] == "LIMIT":
            slot = f"{row['object']}:{row['action']}" if "action" in row else row["object"]
            if limits.get(slot) != ev_id:
                active = False

        applicability = "MATCH"
        if is_revoked:
            applicability = "REVOKED"
            for secret_field in ("text", "evidence", "input", "next_step"):
                row.pop(secret_field, None)
            row["text"] = "[REDACTED BY REVOKE]"
        elif expired:
            applicability = "EXPIRED"
        elif (
            current_workspace_sha256
            and row.get("workspace_sha256")
            and row["workspace_sha256"] != current_workspace_sha256
        ):
            applicability = "STALE"

        if withdrawn_by:
            row["withdrawn_by"] = withdrawn_by
        row["active"] = active
        row["applicability"] = applicability
        history.append(row)

    by_id = {r["id"]: r for r in history}
    for group in (choices, decisions):
        for k, eid in list(group.items()):
            if not by_id.get(eid, {}).get("active"):
                del group[k]
    for k, eid in list(limits.items()):
        r = by_id.get(eid, {})
        if r.get("applicability") == "EXPIRED" or eid in acc["removed"]:
            del limits[k]

    pending = [
        att_id
        for att_id, att in acc["attempts"].items()
        if att["result"] is None and att_id not in revoked
    ]
    failed_attempts = [
        r
        for r in history
        if r["active"]
        and r["kind"] in ("ATTEMPT", "RESULT", "CHECK")
        and r.get("outcome") in ("FAIL", "FAILED", "BLOCKED", "INTERRUPTED")
    ]

    # Recompute latest_next_step from remaining non-revoked rows
    latest_next: Optional[str] = None
    for r in history:
        if r["applicability"] != "REVOKED" and r.get("next_step"):
            latest_next = r["next_step"]

    return {
        "choices": choices,
        "decisions": decisions,
        "limits": limits,
        "attempts": copy.deepcopy(acc["attempts"]),
        "pending": pending,
        "scheduled": copy.deepcopy(acc["scheduled"]),
        "failed_attempts": [
            {
                "id": r["id"],
                "kind": r["kind"],
                "object": r["object"],
                "outcome": r.get("outcome"),
                "text": r["text"],
                "evidence": r.get("evidence"),
                "applicability": r["applicability"],
                "at": r["at"],
            }
            for r in failed_attempts[-10:]
        ],
        "latest_next_step": latest_next,
        "history": history,
    }


class TaskJournal:
    """Append-only JSONL hash-chained task journal decoupled from workspace full scans."""

    def __init__(self, store: ProjectStore, task_id: str) -> None:
        self.store = store
        self.task_id = validate_id(task_id, "task_id")
        self.folder = store.journal_dir(self.task_id)
        self.events_path = self.folder / "events.jsonl"
        self.snapshot_path = self.folder / "snapshot.json"
        self.lock_path = self.folder / "journal.lock"
        self.anchor_path = store.anchor_file(self.task_id)

    def _read_verified_events(self) -> List[Dict[str, Any]]:
        if not self.events_path.is_file():
            if self.anchor_path.is_file():
                anchor, _ = load_json_file(self.anchor_path)
                if anchor.get("count", 0) > 0:
                    raise IntegrityError(
                        "JOURNAL_DELETED",
                        f"Journal events.jsonl for '{self.task_id}' is missing while external anchor expects {anchor['count']} events.",
                    )
            return []

        raw_lines = [ln for ln in self.events_path.read_bytes().splitlines() if ln.strip()]
        events: List[Dict[str, Any]] = []
        prev_sha: Optional[str] = None

        for idx, raw_line in enumerate(raw_lines, 1):
            env = loads_strict(raw_line)
            if not isinstance(env, dict) or env.get("schema") != JOURNAL_SCHEMA:
                raise IntegrityError("INVALID_JOURNAL_SCHEMA", f"Invalid journal line #{idx} schema.")
            if env.get("task_id") != self.task_id or env.get("n") != idx or env.get("previous") != prev_sha:
                raise IntegrityError(
                    "BROKEN_JOURNAL_CHAIN",
                    f"Hash chain broken at event #{idx} in task '{self.task_id}'.",
                )
            if env.get("origin") not in ORIGINS:
                raise IntegrityError("INVALID_JOURNAL_ORIGIN", f"Unknown event origin at #{idx}.")
            line_sha = sha256_bytes(raw_line)
            events.append({**env, "sha256": line_sha})
            prev_sha = line_sha

        if self.anchor_path.is_file():
            anchor, _ = load_json_file(self.anchor_path)
            a_count = anchor.get("count", 0)
            a_head = anchor.get("head")
            if not isinstance(a_count, int) or a_count > len(events):
                raise IntegrityError(
                    "JOURNAL_TRUNCATED",
                    f"Journal for '{self.task_id}' has {len(events)} events, fewer than anchored count {a_count}.",
                )
            if a_count > 0 and events[a_count - 1]["sha256"] != a_head:
                raise IntegrityError(
                    "JOURNAL_TAMPERED",
                    f"Journal for '{self.task_id}' disagrees with external head anchor at #{a_count}.",
                )

        return events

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

        acc = _empty_accumulator()
        start_idx = 0

        if as_of is None and known_at is None and self.snapshot_path.is_file() and events:
            try:
                snap, _ = load_json_file(self.snapshot_path)
                s_count = snap.get("count")
                s_head = snap.get("head")
                has_future_in_prefix = snap.get("has_scheduled", False)
                if (
                    isinstance(s_count, int)
                    and 0 < s_count <= len(events)
                    and events[s_count - 1]["sha256"] == s_head
                    and not has_future_in_prefix
                    and isinstance(snap.get("accumulator"), dict)
                ):
                    acc = copy.deepcopy(snap["accumulator"])
                    start_idx = s_count
            except IntegrityError:
                acc = _empty_accumulator()
                start_idx = 0

        for ev in events[start_idx:]:
            _apply_event_to_acc(acc, ev, when_key=when_key, known_key=known_key)

        state = _finalize_view(
            acc,
            events,
            when_key=when_key,
            current_workspace_sha256=current_workspace_sha256,
        )
        return state, acc

    def _compute_cursor(self, head: Optional[str], state: Dict[str, Any]) -> str:
        stable_projection = {
            "choices": state["choices"],
            "decisions": state["decisions"],
            "limits": state["limits"],
            "pending": state["pending"],
            "count": len(state["history"]),
        }
        return digest(["cursor/2", self.task_id, head, stable_projection])

    def show(
        self,
        *,
        as_of: Optional[str] = None,
        known_at: Optional[str] = None,
        current_workspace_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.folder.exists():
            empty_state = _finalize_view(_empty_accumulator(), [], when_key=parse_timestamp(as_of or now_utc_iso()))
            return {
                "schema": JOURNAL_SCHEMA,
                "task_id": self.task_id,
                "count": 0,
                "head": None,
                "cursor": self._compute_cursor(None, empty_state),
                "state": empty_state,
            }

        with file_lock(self.lock_path, exclusive=False):
            events = self._read_verified_events()
            state, _ = self._replay_with_snapshot(
                events,
                as_of=as_of,
                known_at=known_at,
                current_workspace_sha256=current_workspace_sha256,
            )
            head = events[-1]["sha256"] if events else None

        if events and as_of is None and known_at is None:
            with StateCache(self.store.cache_db) as cache:
                cache.sync_journal_events(self.task_id, events)

        return {
            "schema": JOURNAL_SCHEMA,
            "task_id": self.task_id,
            "count": len(events),
            "head": head,
            "cursor": self._compute_cursor(head, state),
            "state": state,
        }

    def append(
        self,
        item: Dict[str, Any],
        *,
        origin: str = "AGENT",
        cursor: Optional[str] = None,
        workspace_sha256: Optional[str] = None,
        force_snapshot: bool = False,
    ) -> Dict[str, Any]:
        """Validate and append an event atomically; optional cursor enforces optimistic concurrency on the journal."""
        if origin not in ORIGINS:
            raise ValidationError("INVALID_ORIGIN", f"Origin must be one of {sorted(ORIGINS)}.")
        if workspace_sha256 is not None:
            validate_sha256(workspace_sha256, "workspace_sha256")
        normalized = validate_event_item(item)

        self.folder.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock_path, exclusive=True):
            events = self._read_verified_events()

            for existing in events:
                if existing["item"]["id"].casefold() == normalized["id"].casefold():
                    if existing["item"] == normalized and existing["origin"] == origin:
                        state, _ = self._replay_with_snapshot(events, current_workspace_sha256=workspace_sha256)
                        head = events[-1]["sha256"]
                        return {
                            "schema": JOURNAL_SCHEMA,
                            "task_id": self.task_id,
                            "count": len(events),
                            "head": head,
                            "cursor": self._compute_cursor(head, state),
                            "write": "ALREADY_RECORDED",
                            "event": existing,
                            "state": state,
                        }
                    raise ValidationError(
                        "EVENT_ID_REUSED",
                        f"Event ID '{normalized['id']}' already exists with different content.",
                    )

            before_state, acc = self._replay_with_snapshot(events, current_workspace_sha256=workspace_sha256)
            before_head = events[-1]["sha256"] if events else None
            before_cursor = self._compute_cursor(before_head, before_state)

            if cursor is not None and cursor != before_cursor:
                raise RetryableError(
                    "CURSOR_MISMATCH",
                    "Task journal advanced concurrently; refresh task state and retry.",
                    details={"expected_cursor": before_cursor},
                )

            now = now_utc_iso()
            next_n = len(events) + 1
            envelope_to_write = {
                "schema": JOURNAL_SCHEMA,
                "task_id": self.task_id,
                "n": next_n,
                "previous": before_head,
                "at": now,
                "origin": origin,
                "workspace_sha256": workspace_sha256,
                "item": normalized,
            }

            trial_acc = copy.deepcopy(acc) if acc is not None else _empty_accumulator()
            temp_sha = digest(envelope_to_write)
            trial_env = {**envelope_to_write, "sha256": temp_sha}
            _apply_event_to_acc(trial_acc, trial_env, when_key=parse_timestamp(now), known_key=None)

            raw_line = append_jsonl_line(self.events_path, envelope_to_write, mode=0o600)
            actual_sha = sha256_bytes(raw_line.rstrip(b"\n"))
            committed_env = {**envelope_to_write, "sha256": actual_sha}
            if normalized["id"] in trial_acc["rows"]:
                trial_acc["rows"][normalized["id"]]["sha256"] = actual_sha
            events.append(committed_env)

            atomic_write_json(
                self.anchor_path,
                {
                    "task_id": self.task_id,
                    "count": next_n,
                    "head": actual_sha,
                    "updated_at": now,
                },
                pretty=False,
                mode=0o600,
            )

            if force_snapshot or (next_n % SNAPSHOT_INTERVAL == 0):
                atomic_write_json(
                    self.snapshot_path,
                    {
                        "task_id": self.task_id,
                        "count": next_n,
                        "head": actual_sha,
                        "has_scheduled": bool(trial_acc["scheduled"] or trial_acc.get("has_future")),
                        "accumulator": trial_acc,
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
            after_cursor = self._compute_cursor(actual_sha, after_state)

        with StateCache(self.store.cache_db) as cache:
            cache.sync_journal_events(self.task_id, events)

        return {
            "schema": JOURNAL_SCHEMA,
            "task_id": self.task_id,
            "count": next_n,
            "head": actual_sha,
            "cursor": after_cursor,
            "write": "APPENDED",
            "event": committed_env,
            "state": after_state,
        }
