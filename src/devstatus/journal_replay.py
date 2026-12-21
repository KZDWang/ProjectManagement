"""Pure journal event validation and replay reducer (no I/O): accumulator, bi-temporal view, and conflicts."""
from __future__ import annotations

import copy
import secrets
import unicodedata
from typing import Any, Dict, List, Optional, Set, Tuple

from .atomic import parse_timestamp, validate_id, visible_text
from .errors import BlockedError, IntegrityError, ValidationError

JOURNAL_SCHEMA = "devstatus-work/3"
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
        "RESOLVE",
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
# Owner controls: an agent may not set, lift, or scrub these (see policy.require_human).
HUMAN_ONLY_EVENT_KINDS = frozenset({"LIMIT", "WITHDRAW", "REVOKE"})
MAX_EVENT_PATHS = 40


def validate_event_item(item: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(item, dict):
        raise ValidationError("INVALID_EVENT", "Journal event item must be a JSON object.")
    kind = str(item.get("kind", "")).upper()
    if kind not in EVENT_KINDS:
        raise ValidationError("INVALID_EVENT_KIND", f"Unsupported event kind '{kind}'.")

    # Event IDs double as file names; lowercase them so case-insensitive file systems cannot merge two events.
    ev_id = validate_id(str(item.get("id") or f"{kind.lower()}-{secrets.token_hex(6)}"), "event_id").lower()
    # Topics are journal keys, never paths. Reserve ":" for the topic/action separator.
    topic = item.get("object", "task")
    obj = unicodedata.normalize("NFC", topic.strip(" ")) if isinstance(topic, str) else ""
    if not 1 <= len(obj) <= 128 or not obj[0].isalnum() or any(not (c.isalnum() or c in " _.-") for c in obj):
        raise ValidationError(
            "INVALID_TOPIC", "Start the topic with a letter or number. Use up to 128 letters, numbers, spaces, _, . or -.",
        )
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

    if kind in ("WITHDRAW", "UNDO", "RESULT", "REVOKE", "RESOLVE"):
        ref = item.get("ref")
        if not ref:
            raise ValidationError("MISSING_EVENT_REF", f"Event kind '{kind}' requires a target 'ref' event ID.")
        normalized["ref"] = validate_id(str(ref), "ref").lower()

    if kind in OUTCOME_KINDS:
        outcome = str(item.get("outcome", "")).upper()
        if outcome not in OUTCOME_KINDS[kind]:
            raise ValidationError(
                "INVALID_EVENT_OUTCOME",
                f"Outcome '{outcome}' invalid for {kind}; expected one of {sorted(OUTCOME_KINDS[kind])}.",
            )
        normalized["outcome"] = outcome

    if item.get("round") is not None:
        if type(item["round"]) is not int or item["round"] < 1:
            raise ValidationError("INVALID_ROUND", "Round must be a positive integer.")
        normalized["round"] = item["round"]
    if "evidence" in item and item["evidence"] is not None:
        normalized["evidence"] = str(item["evidence"])
    if "input" in item and item["input"] is not None:
        normalized["input"] = str(item["input"])
    elif kind == "START":
        normalized["input"] = text
    raw_paths = item.get("paths")
    if raw_paths:
        if not isinstance(raw_paths, (list, tuple)) or not all(isinstance(x, str) and x.strip() for x in raw_paths):
            raise ValidationError("INVALID_EVENT_PATHS", "Event 'paths' must be a list of relative path strings.")
        normalized["paths"] = sorted({x.strip() for x in raw_paths})[:MAX_EVENT_PATHS]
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
        "conflicts": [],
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
                "text": item["text"],
                "effective_at": eff_str,
            }
        return

    slot = f"{obj}:{item['action']}" if (kind == "LIMIT" and "action" in item) else obj

    boundaries = acc.get("rounds", [])
    current_round = len(boundaries) + 1
    inferred = 1 + sum(parse_timestamp(stamp) <= min(eff_key, recorded_key) for stamp in boundaries)
    round_id = item.get("round", inferred)
    if round_id > inferred:
        raise ValidationError("INVALID_ROUND", "Cannot assign work to a later round.")
    if kind == "CHOOSE" and round_id != current_round:
        pass  # A prior working choice belongs only to the historical view.
    elif kind in ("CHOOSE", "DECIDE"):
        group = acc["choices" if kind == "CHOOSE" else "decisions"]
        current = acc["rows"].get(group.get(slot, ""))
        # The current value is the one that took effect LAST, not the one recorded last: back-filling an
        # earlier decision must not displace a newer one. Ties go to the later record.
        # A late note from an earlier round cannot displace a newer decision.
        if current is None or (current["round"], parse_timestamp(current["effective_at"])) <= (round_id, eff_key):
            group[slot] = ev_id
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
            if att["result"] is None and att["object"] == obj and att["round"] == round_id:
                raise BlockedError(
                    "UNRESOLVED_ATTEMPT",
                    f"Unresolved attempt '{pend_id}' already in progress on '{obj}'. Record its RESULT first.",
                )
        acc["attempts"][ev_id] = {
            "id": ev_id,
            "object": obj,
            "action": action,
            "started_at": envelope["at"],
            "round": round_id,
            "workspace_sha256": envelope.get("workspace_sha256"),
            "result": None,
            "outcome": None,
        }
    elif kind == "RESOLVE":
        target = acc["rows"].get(item["ref"])
        if (not target or target["kind"] not in ("ATTEMPT", "RESULT")
                or target.get("outcome") not in {"FAIL", "FAILED", "BLOCKED", "INTERRUPTED"}):
            raise ValidationError("INVALID_FAILURE_REF", "Resolve a failed ATTEMPT or RESULT by its event ID.")
        round_id = target["round"]
    elif kind == "RESULT":
        ref = item["ref"]
        att = acc["attempts"].get(ref)
        if not att or att["result"] is not None:
            raise ValidationError("UNKNOWN_ATTEMPT_REF", f"RESULT references unknown or already resolved attempt '{ref}'.")
        round_id = att["round"]
        att["result"] = ev_id
        att["outcome"] = item["outcome"]

    if item.get("next_step"):
        acc["latest_next_step"] = item["next_step"]

    row = {
        **item,
        "n": envelope["n"],
        "round": round_id,
        "at": envelope["at"],
        "effective_at": eff_str,
        "until": until_str,
        "origin": envelope["origin"],
        "workspace_sha256": envelope.get("workspace_sha256"),
        "sha256": envelope["sha256"],
    }
    acc["rows"][ev_id] = row
    acc["order"].append(ev_id)


def _dedupe_failures(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse failures with the same object, text, and files into one reminder carrying a repeat count.

    History keeps every record; this only stops the same lesson from filling the brief ten times.
    """
    merged: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}
    for r in rows:
        key = (r["object"], r["text"].strip().casefold(), tuple(r.get("paths", [])))
        prev = merged.pop(key, None)
        merged[key] = {
            "id": r["id"],
            "kind": r["kind"],
            "object": r["object"],
            "outcome": r.get("outcome"),
            "text": r["text"],
            "evidence": r.get("evidence"),
            "paths": r.get("paths", []),
            "applicability": r["applicability"],
            "at": r["at"],
            "until": r.get("until"),
            "count": (prev["count"] if prev else 0) + 1,
            "ids": (prev["ids"] if prev else []) + [r["id"]],
        }
    return list(merged.values())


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

    current_round = 1 + len(acc.get("rounds", []))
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
        if row["kind"] in ("ATTEMPT", "START", "RESULT", "CHECK", "CHOOSE") and row["round"] != current_round:
            active = False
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
    # Resolutions retire reminders, never the underlying evidence. A later failed
    # attempt (even with the same wording) starts a fresh reminder.
    resolved: Dict[str, str] = {}
    retired: Dict[Tuple[str, str, Tuple[str, ...]], str] = {}
    later_pass = None
    for row in reversed(history):
        if not row["active"]:
            continue
        if row["kind"] == "RESOLVE":
            resolved[row["ref"]] = row["id"]
        elif row["kind"] == "CHECK" and row["origin"] == "TOOL":
            if row.get("outcome") == "PASS":
                later_pass = row["id"]
            elif later_pass:
                resolved[row["id"]] = later_pass
        if row["kind"] in ("ATTEMPT", "RESULT") and row.get("outcome") in ("FAILED", "FAIL", "INTERRUPTED", "BLOCKED"):
            key = (row["object"], row["text"].strip().casefold(), tuple(row.get("paths", [])))
            if row["id"] in resolved:
                retired[key] = resolved[row["id"]]
            elif key in retired:
                resolved[row["id"]] = retired[key]
        if row["id"] in resolved:
            row.update(active=False, applicability="RESOLVED", resolved_by=resolved[row["id"]])
    # Only the newest checkpoint per subject in this round is current.
    checkpoints: Dict[str, str] = {}
    for row in reversed(history):
        if row["active"] and row["kind"] == "NOTE":
            if row["round"] != current_round or row["object"] in checkpoints:
                row["active"] = False
            else:
                checkpoints[row["object"]] = row["id"]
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
        if att["result"] is None and att_id not in revoked and att["round"] == current_round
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
        if r["round"] == current_round and r["active"] and r.get("next_step"):
            latest_next = r["next_step"]

    return {
        "round": current_round,
        "choices": choices,
        "decisions": decisions,
        "limits": limits,
        "attempts": copy.deepcopy(acc["attempts"]),
        "pending": pending,
        "scheduled": copy.deepcopy(acc["scheduled"]),
        "checkpoints": checkpoints,
        "failed_attempts": _dedupe_failures(failed_attempts)[-10:],
        "latest_next_step": latest_next,
        "conflicts": list(acc.get("conflicts", [])),
        "history": history,
    }
