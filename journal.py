"""Local synthetic work log. Only the ordered originals define the current view."""
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import stat
import sys

import devstatus as ds
from devstatus import require
from documents import fields
import documents
import handoff
import portfolio

SCHEMA = "devstatus-work/1"
# The offline adapter models actors, it cannot authenticate people.
ROLES = {"registrar": {"REGISTER", "GOAL"},
         "owner": {"OPEN", "CLOSE", "DECIDE", "LIMIT", "WITHDRAW", "REVOKE"},
         "worker": {"CHOOSE", "ATTEMPT", "CHECK", "UNDO", "START", "RESULT"}}
OUTCOMES = {"ATTEMPT": {"FAILED", "INTERRUPTED", "TRIED"},
            "CHECK": {"PASS", "FAIL", "BLOCKED", "NOT_RUN"},
            "RESULT": {"PASS", "FAIL", "FAILED", "BLOCKED", "INTERRUPTED", "NOT_RUN"},
            "CLOSE": {"DONE", "CANCELLED"}}
SLOTS = {"REGISTER": "objects", "GOAL": "objects", "CHOOSE": "choices",
         "DECIDE": "decisions", "LIMIT": "limits"}
SOURCES = {"EXPLICIT", "OBSERVED", "PRESET", "TOOL", "REQUEST"}
GOAL_FIELDS = {"invariants", "writes", "depends_on", "stop", "next_step", "problem"}
TIMED = {"CHOOSE", "LIMIT", "DECIDE", "ATTEMPT", "CHECK"}


instant = documents.business_time


def validate(item):
    require(isinstance(item, dict), "expected work event")
    kind = item["kind"]
    require(kind in ROLES.get(item["actor"], ()), "actor cannot record this event")
    required = {"id", "actor", "kind", "object", "text"}
    optional = {"track", "authority", "source_ref"}
    if kind in ("REGISTER", "GOAL"):
        optional |= GOAL_FIELDS
        if kind == "REGISTER":
            optional.add("effective_at")
    if kind in TIMED:
        optional |= {"effective_at", "until"}
    if kind in ("LIMIT", "START"):
        optional.add("action")
    if kind in ("WITHDRAW", "UNDO", "GOAL", "RESULT", "REVOKE", "CLOSE"):
        required.add("ref")
    if kind in OUTCOMES:
        required |= {"evidence", "outcome"}
        require(item["outcome"] in OUTCOMES[kind], "invalid outcome")
    if kind in ("OPEN", "CLOSE"):
        require(item["object"] == "task" and "track" not in item, "invalid lifecycle scope")
        required.add("authority")
    if kind == "START":
        required.add("input")
    if kind in ("START", "RESULT"):
        optional.add("condition")
    if kind == "RESULT":
        optional.add("hypothesis")
    require(required <= item.keys() <= required | optional, "invalid event fields")
    for k in ("id", "object", "ref", "action"):
        if k in item:
            portfolio.identifier(item[k])
    require(item.get("track", "main") in ("main", "demo"), "invalid track")
    require(not item["object"].casefold().startswith("demo."), "use track for demo scope")
    if "action" in item:
        require(item["action"] == item["action"].casefold(), "expected canonical action")
    for k in item:
        if k in ("writes", "invariants", "depends_on"):
            require(isinstance(item[k], list) and all(ds.text(s) for s in item[k]), "invalid scope")
            if k == "writes":
                for path in item[k]:
                    portfolio.relative(path)
            if k == "depends_on":
                for name in item[k]:
                    portfolio.identifier(name)
        else:
            ds.text(item[k])
    for k in ("effective_at", "until"):
        if k in item:
            instant(item[k])


def object_key(item):
    return ("demo/" if item.get("track") == "demo" else "") + item["object"]


def overlap(left, right):
    for a in map(portfolio.canonical, left.get("writes", [])):
        for b in map(portfolio.canonical, right.get("writes", [])):
            if portfolio.within(a, b) or portfolio.within(b, a):
                return True
    return False


# Only populated from an independently checked chain. Never deserialize a
# projection from the writable index. Each caller forks before mutating it.
_PREFIXES = OrderedDict()
_PREFIX_LOCK = Lock()


def project(events, version, *, as_of=None, known_at=None, _cache_key=None):
    """Replay registered events in commit order, using two distinct time cutoffs."""
    now = instant(dt.datetime.now(dt.timezone.utc).isoformat())
    known = instant(known_at) if known_at else now
    when = instant(as_of) if as_of else now
    require(known <= now, "future registration cutoff")
    # Current access controls also apply to a historical query.
    revoked = {e["item"]["ref"] for e in events if e["item"]["kind"] == "REVOKE"}
    latest = {group: {} for group in SLOTS.values()}
    ids, history, removed, spellings, seen = {}, [], {}, {}, set()
    attempts, review, blocked, scheduled = {}, {}, {}, {}
    opening, closed = None, None
    rows, field_sources = {}, {}
    pending = {}
    start = 0
    transition = None
    payload = 0
    if _cache_key is not None and not as_of and not known_at:
        with _PREFIX_LOCK:
            saved = _PREFIXES.get(_cache_key)
        if (saved and saved["version"] == version and saved["count"] <= len(events)
                and saved["head"] == ds.digest(events[saved["count"]-1])
                and saved["when"] <= when
                and (not saved["transition"] or when < saved["transition"])):
            start = saved["count"]
            payload = saved["payload"]
            transition = saved["transition"]
            opening, closed = saved["opening"], saved["closed"]
            latest = {k: v.copy() for k, v in saved["latest"].items()}
            ids, removed = saved["ids"].copy(), saved["removed"].copy()
            spellings, seen = saved["spellings"].copy(), saved["seen"].copy()
            blocked, scheduled = saved["blocked"].copy(), saved["scheduled"].copy()
            field_sources = saved["field_sources"].copy()
            attempts = {k: a.copy() for k, a in saved["attempts"].items()}
            pending = {k: a for k, a in attempts.items() if not a["result"]}
            rows = saved["rows"].copy()
            history = list(rows.values())
    for number, event in enumerate(events[start:], start + 1):
        if _cache_key is not None:
            payload += len(encode(event))
        recorded = instant(event["at"])
        if known_at and recorded > known:
            continue
        item = event["item"]
        validate(item)
        require(event["origin"] != "REQUEST" or item["kind"] in ("REGISTER", "GOAL", "CHOOSE", "LIMIT"),
                "business request cannot approve or execute")
        require(event["origin"] != "TOOL" or item["kind"] in ("START", "RESULT", "CHECK"),
                "tool can only record an attempt or check")
        require(event["origin"] != "OBSERVED" or item["kind"] == "CHECK",
                "observation must be a check")
        key, obj, kind = item["id"], object_key(item), item["kind"]
        require(portfolio.canonical(key) not in seen, "duplicate event")
        seen.add(portfolio.canonical(key))
        require(spellings.setdefault(portfolio.canonical(obj), obj) == obj, "ambiguous object")
        effective = instant(item.get("effective_at", event["at"]))
        end = instant(item["until"]) if "until" in item else None
        require(not end or effective < end, "invalid validity interval")
        if kind == "REGISTER":
            require(effective <= recorded, "future registration")
        if effective > when:
            transition = min(transition or effective, effective)
            if kind in ("LIMIT", "DECIDE") and recorded <= when:
                ids[key] = item
                scheduled[key] = dict(kind=kind, object=obj, effective_at=item["effective_at"],
                                      action=item.get("action", "all"))
            continue
        ref = item.get("ref")
        slot = obj + (":" + item["action"] if kind == "LIMIT" and "action" in item else "")
        if kind == "OPEN":
            require(key != "initial", "reserved implicit opening")
            require(not opening or closed, "task already open")
            opening, closed = key, None
            blocked.clear()
        elif opening is None:
            opening = "initial"
        if kind == "CLOSE":
            require(not closed and ref == opening, "wrong opening")
            closed = key
            for group in latest.values():
                group.clear()
            scheduled.clear()
            blocked.clear()
        elif kind not in ("OPEN", "RESULT", "REVOKE"):
            require(not closed, "task closed")
        owner = opening
        goal = latest["objects"].get(obj)
        if kind in ("REGISTER", "GOAL"):
            require(portfolio.canonical(item["object"]) != portfolio.canonical("observed-check"),
                    "reserved check object")
            # Track the event that actually supplied each value, even across many
            # revisions. A structural ref does not source the new goal's own text.
            supplied = {name: key for name in GOAL_FIELDS if name in item}
            if kind == "GOAL":
                require(goal == ref, "wrong goal revision")
                supplied = {**field_sources[goal], **supplied}
                item = {**{k: ids[goal][k] for k in GOAL_FIELDS if k in ids[goal]}, **item}
            field_sources[key] = supplied
            if goal:
                same_scope = kind == "GOAL" and all(
                    item.get(name, []) == ids[goal].get(name, [])
                    for name in ("writes", "depends_on", "invariants"))
                require(not any(entry["object"] == obj for entry in scheduled.values()),
                        "withdraw scheduled decisions and limits before changing scope")
                for controls in (latest["decisions"], latest["limits"]):
                    for name, control in list(controls.items()):
                        if object_key(ids[control]) == obj:
                            limit = ids[control]
                            if (same_scope and limit["kind"] == "LIMIT"
                                    and limit.get("action", "all") != "all"
                                    and instant(rows[control]["effective_at"]) <= recorded
                                    and ("until" not in limit or recorded < instant(limit["until"]))):
                                continue
                            require("until" in ids[control] and instant(ids[control]["until"]) <= recorded,
                                    "withdraw decisions and limits before changing scope")
                            del controls[name]
                latest["choices"].pop(obj, None)
            goal = key
            blocked.pop(obj, None)
        elif event["origin"] == "OBSERVED":
            require(kind == "CHECK" and obj == "observed-check", "invalid automatic event")
        elif kind not in ("OPEN", "CLOSE", "RESULT", "REVOKE", "WITHDRAW", "UNDO"):
            require(goal, "unregistered object")
        if kind in SLOTS:
            group = latest[SLOTS[kind]]
            prior = group.get(slot)
            if prior and kind in ("DECIDE", "LIMIT"):
                require("until" in ids[prior] and instant(ids[prior]["until"]) <= effective,
                        "withdraw the current decision first")
            # A late historical choice cannot overwrite a newer business choice.
            if not prior or instant(rows[prior]["effective_at"]) <= effective:
                group[slot] = key
        if kind in ("WITHDRAW", "UNDO", "REVOKE"):
            require(ref in ids and object_key(ids[ref]) == obj, "unknown reference")
            prior = ids[ref]
            pk = prior["kind"]
            if kind == "REVOKE":
                require(pk not in ("LIMIT", "OPEN", "CLOSE", "WITHDRAW", "REVOKE"),
                        "access revocation does not withdraw controls")
            else:
                eligible = ("DECIDE", "LIMIT", "REGISTER", "GOAL") if kind == "WITHDRAW" else ("CHOOSE",)
                target = obj + (":" + prior["action"] if pk == "LIMIT" and "action" in prior else "")
                require(pk in eligible, "inactive or wrong reference")
                group = latest[SLOTS[pk]]
                if ref in scheduled:
                    del scheduled[ref]
                elif group.get(target) == ref:
                    del group[target]
                else:
                    # A current undo/withdrawal cannot cancel a later scheduled successor.
                    successor = group.get(target)
                    require(successor and instant(rows[successor]["effective_at"]) > recorded
                            and rows[ref]["opening"] == opening and rows[ref]["goal"] == goal,
                            "inactive or wrong reference")
                removed[ref] = key
                if pk in ("REGISTER", "GOAL"):
                    require("authority" in item, "goal withdrawal needs authority")
                    latest["choices"].pop(obj, None)
                    latest["decisions"].pop(obj, None)
                    affected = [prior]
                    for source in affected:
                        for other, goal_id in latest["objects"].items():
                            related = ids[goal_id]
                            linked = (source.get("track", "main") == related.get("track", "main")
                                      and source["object"] in related.get("depends_on", []))
                            if other not in blocked and (linked or overlap(source, related)):
                                blocked[other] = ref
                                affected.append(related)
        if kind == "START":
            action = item.get("action", "debug")
            require(obj not in blocked and not any(
                object_key(ids[l]) == obj and ids[l].get("action", "all") in ("all", action)
                and instant(rows[l]["effective_at"]) <= effective
                and ("until" not in ids[l] or instant(ids[l]["until"]) > effective)
                for l in latest["limits"].values()), "attempt restricted")
            require(not any(a["object"] == obj or overlap(ids[a["goal"]], ids[goal])
                            for a in pending.values()),
                    "unresolved attempt")
            attempts[key] = dict(object=obj, opening=opening, goal=goal, version=event["version"],
                                 input_sha256=ds.digest(item["input"]), result=None)
            pending[key] = attempts[key]
        if kind == "RESULT":
            attempt = pending.pop(ref, None)
            require(attempt and attempt["object"] == obj and not attempt["result"],
                    "unknown or resolved attempt")
            owner, goal = attempt["opening"], attempt["goal"]
            attempt["result"] = key
        ids[key] = item
        row = dict(**item, source=dict(file=filename(number), sha256=ds.digest(event)),
                   at=event["at"], origin=event["origin"], version=event["version"],
                   opening=owner, goal=goal, scoped_object=obj,
                   applicability="MATCH" if event["version"] == version else "STALE")
        row.setdefault("effective_at", event["at"])
        row.setdefault("authority", "SYNTHETIC_ROLE_ONLY")
        if kind == "RESULT":
            row["hypothesis_status"] = "UNVERIFIED" if "hypothesis" in item else None
            row["attempt_version"] = attempts[ref]["version"]
            row["evidence_sha256"] = ds.digest(item["evidence"])
            if row["attempt_version"] != version:
                row["applicability"] = "STALE"
        rows[key] = row
        history.append(row)
    if _cache_key is not None and events and not as_of and not known_at:
        # Keep the pre-redaction fold. Expiry, withdrawals, inherited fields,
        # late revocations and holds must be re-evaluated over the whole view.
        if len(events) > start and len(events) <= 16384 and payload <= 8 * 1024 * 1024:
            snapshot = dict(version=version, count=len(events), head=ds.digest(events[-1]),
                            events=tuple(events), payload=payload,
                            when=when, transition=transition, opening=opening, closed=closed,
                            latest={k: v.copy() for k, v in latest.items()}, ids=ids,
                            removed=removed, spellings=spellings, seen=seen, rows=rows,
                            field_sources=field_sources, blocked=blocked.copy(),
                            scheduled=scheduled, attempts={k: a.copy() for k, a in attempts.items()})
            with _PREFIX_LOCK:
                _PREFIXES[_cache_key] = snapshot
                _PREFIXES.move_to_end(_cache_key)
                while len(_PREFIXES) > 4:
                    _PREFIXES.popitem(last=False)
        # No mutable data in a response may alias a cached prefix.
        rows = {k: dict(v, source=v["source"].copy()) for k, v in rows.items()}
        history = list(rows.values())
        scheduled = {k: v.copy() for k, v in scheduled.items()}
        for row in history:
            for field in ("writes", "depends_on", "invariants"):
                if field in row:
                    row[field] = list(row[field])
    for row in history:
        key = row["id"]
        obj = row["scoped_object"]
        row["active"] = not closed and row["opening"] == opening and (
            not row["goal"] or latest["objects"].get(obj) == row["goal"])
        if row["kind"] == "LIMIT":
            row["active"] = key in latest["limits"].values()
        if key in removed:
            row["withdrawn_by"] = removed[key]
            row["active"] = False
        if row["kind"] == "CHOOSE" and latest["choices"].get(obj) != key:
            row["active"] = False
        expired = "until" in row and instant(row["until"]) <= when
        if key in field_sources and key not in revoked:
            sources = field_sources[key]
            row["field_sources"] = {name: src for name, src in sources.items() if src not in revoked}
            for name in sources.keys() - row["field_sources"].keys():
                row.pop(name, None)
        revoked_ref = row["kind"] != "GOAL" and row.get("ref") in revoked
        revoked_goal = row["kind"] != "LIMIT" and row["goal"] in revoked
        if key in revoked or revoked_ref or revoked_goal or expired:
            for field in ("text", "evidence", "input", "condition", "hypothesis", "source_ref",
                          "invariants", "writes", "depends_on", "stop", "problem", "next_step", "authority"):
                row.pop(field, None)
            row.update(active=False, applicability="REVOKED" if not expired else "EXPIRED")
    for group, slots in latest.items():
        for obj, key in list(slots.items()):
            status = rows[key]["applicability"]
            if status in ("REVOKED", "EXPIRED") or (
                    (status == "STALE" or obj in blocked) and group in ("choices", "decisions")):
                if group == "limits" and status == "REVOKED":
                    continue
                rows[key]["active"] = False
                review.setdefault(group, {})[obj] = slots.pop(obj)
    for key, a in attempts.items():
        a["holds"] = [] if a["result"] else sorted(
            obj for obj, goal in latest["objects"].items()
            if a["object"] == obj or overlap(ids[a["goal"]], ids[goal]))
        if rows[key]["applicability"] == "REVOKED":
            a.pop("input_sha256", None)
        a["current"] = bool(not closed and a["opening"] == opening
                            and latest["objects"].get(a["object"]) == a["goal"])
    return dict(**latest, needs_review=review, history=history, opening=opening, closed_by=closed,
                status="CLOSED" if closed else "OPEN" if opening else "EMPTY",
                attempts=attempts, pending=[k for k, a in attempts.items() if not a["result"]],
                blocked=blocked, scheduled=scheduled, execution="NOT_GRANTED", release="UNKNOWN")


def filename(n):
    return f"{n:012d}.json"


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode()


def replace(folder, name, value):
    path = ds.local_path(folder / name)
    if path.exists():
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe destination")
    tmp = ds.local_path(folder / (".pending-" + secrets.token_hex(16)))
    with tmp.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(encode(value))
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)

class Journal:
    def __init__(self, registry, project_id, change):
        self.registry = ds.local_path(Path(registry).absolute())
        root = self.registry.parent
        require(self.registry.name == "portfolio.json" and
                (root == ds.BASE or (root.parent == ds.BASE and root.name.startswith(".test-"))),
                "work requires a registered local example")
        self.binding = dict(project=portfolio.identifier(project_id), change=portfolio.identifier(change))
        self.folder = root / ".local" / "work-v1" / ds.digest(self.binding)

    def observe(self):
        cfg, revision = ds.load(self.registry, guard=ds.local_path)
        project_id, task = self.binding["project"], self.binding["change"]
        selection = portfolio.select(cfg, self.registry.parent, project_id, task)
        report = handoff.query(self.registry, project_id, task)
        refs = {}
        for key, root in selection.repos.items():
            ds.independent_repo(root, selection.input_guard)
            ref = ds.git(root, "symbolic-ref", "--quiet", "HEAD", missing=True)
            refs[key] = ref.decode().rstrip("\n") if ref else None
        require(ds.load(self.registry, guard=ds.local_path)[1] == revision, "registration changed")
        return report, ds.digest([report["state_sha256"], cfg["projects"][project_id], refs])

    @contextmanager
    def locked(self, write):
        folder = ds.local_path(self.folder)
        if write:
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not folder.exists():
            yield None
            return
        with ds.directory_fd(folder) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            require(os.path.samestat(os.fstat(fd), folder.lstat()), "log replaced")
            yield fd

    def read(self):
        """Uncached original chain for independent replay."""
        with self.locked(False) as fd:
            return self._read(fd, reuse=False) if fd is not None else []

    def _read(self, fd, *, reuse=True):
        names = sorted(name for name in os.listdir(fd)
                       if name not in ("index.json", "checkpoint.json")
                       and not name.startswith(".pending-"))
        with _PREFIX_LOCK:
            saved = _PREFIXES.get(self.folder) if reuse else None
        prefix = saved["events"] if saved else ()
        rows, previous = [], None
        for n, name in enumerate(names, 1):
            require(name == filename(n), "missing or unexpected work original")
            with ds.reader(self.folder / name, parent_fd=fd) as (stream, _):
                raw = stream.read()
            actual = hashlib.sha256(raw).hexdigest()
            # Match every original, not just the tip. An altered middle event
            # cannot borrow a cached successor or a valid-looking checkpoint.
            if n <= len(prefix) and actual == (prefix[n]["previous"] if n < len(prefix)
                                               else saved["head"]):
                event = prefix[n-1]
            else:
                event = json.loads(raw, object_pairs_hook=ds.unique)
                fields(event, "schema binding n previous version origin at item")
                require(event["schema"] == SCHEMA and event["origin"] in SOURCES
                        and ds.digest(event) == actual, "invalid work chain")
                ds.sha(event["version"])
            require(event["binding"] == self.binding and event["n"] == n
                    and event["previous"] == previous, "invalid work chain")
            ds.timestamp(event["at"])
            rows.append(event)
            previous = actual
        require(os.path.samestat(os.fstat(fd), ds.local_path(self.folder).lstat()), "log replaced")
        # The checkpoint witnesses a committed prefix, never an inferred event.
        try:
            pin, _ = ds.load(self.folder / "checkpoint.json", guard=ds.local_path)
        except FileNotFoundError:
            pin = None
        if pin is not None:
            n = pin["count"]
            require(type(n) is int and 0 < n <= len(rows) and ds.digest(rows[n-1]) == pin["head"],
                    "work history was truncated or replaced")
        return rows

    def view(self, report, version, rows):
        state = project(rows, version, _cache_key=self.folder)
        head = ds.digest(rows[-1]) if rows else None
        index = dict(count=len(rows), head=head, view_sha256=ds.digest(state))
        try:
            cache, _ = ds.load(self.folder / "index.json", guard=ds.local_path)
        except FileNotFoundError:
            health = "MISSING" if rows else "EMPTY"
        except (ValueError, RecursionError):
            health = "DAMAGED"
        else:
            health = "MATCH" if index == cache else "OUTDATED"
        return dict(schema=SCHEMA, binding=self.binding, version=version, cursor=ds.digest(
            [self.binding, head, version, index["view_sha256"]]), head=head, state=state, index=health, handoff=report)

    def show(self, *, as_of=None, known_at=None):
        with self.locked(False) as fd:
            report, version = self.observe()
            if fd is None:
                require(not self.folder.exists(), "log appeared during query, reopen task")
            rows = self._read(fd, reuse=as_of is None and known_at is None) if fd is not None else []
            if as_of is None and known_at is None:
                return self.view(report, version, rows)
            cfg, _ = ds.load(self.registry, guard=ds.local_path)
            selected = portfolio.select(cfg, self.registry.parent, **self.selection_args())
            return dict(schema=SCHEMA, binding=self.binding, as_of=as_of, known_at=known_at,
                        scope="HISTORY_ONLY", current_version=version,
                        state=project(rows, version, as_of=as_of, known_at=known_at),
                        documents=documents.inspect(selected, as_of=as_of, known_at=known_at))

    def selection_args(self):
        return dict(project_id=self.binding["project"], change_id=self.binding["change"])

    def adopt(self, cursor, approval):
        """Only an explicit synthetic approval can publish an original in B."""
        ds.sha(cursor)
        cfg, revision = ds.load(self.registry, guard=ds.local_path)
        selected = portfolio.select(cfg, self.registry.parent, **self.selection_args())
        with self.locked(True) as fd:
            report, version = self.observe()
            rows = self._read(fd)
            current = self.view(report, version, rows)
            reader = documents.Originals(selected)
            reader.catalog()
            for entry in reader.ledger:
                if entry["decision"]["id"] == approval["id"]:
                    require(entry["approval_sha256"] == ds.digest(approval), "decision ID reused")
                    original = report["adoption"][entry["decision"]["purpose"]]
                    require(not original["issues"] and original["status"] != "CONFLICT",
                            "adoption requires verification")
                    return dict(current, write="ALREADY_ADOPTED")
            def recheck():
                require(self.observe()[1] == version and
                        ds.load(self.registry, guard=ds.local_path)[1] == revision,
                        "inputs changed during adoption")
                state = project(rows, version)
                require(not state["closed_by"] and report["control"]["state"] != "PAUSED",
                        "task closed or paused")
                obj = object_key(dict(object=approval["purpose"], track=approval["track"]))
                require(not any(obj in a["holds"] for a in state["attempts"].values()),
                        "unresolved attempt")
                require(obj not in state["blocked"] and not any(
                    k in state["limits"] for k in (obj, obj + ":all", obj + ":adopt")),
                    "adoption restricted")
            require(cursor == current["cursor"], "work or inputs changed, reopen task")
            recheck()
            documents.publish(selected, approval, recheck, replace)
            return dict(self.view(*self.observe(), rows), write="ADOPTED")

    def update(self, cursor, item=None, origin="EXPLICIT"):
        """A missing item requests reconstruction. Always verify the originals."""
        ds.sha(cursor)
        require(origin in SOURCES, "invalid origin")
        if item is not None:
            validate(item)
        # Check task membership before creating any storage, then bind observations under lock.
        cfg, _ = ds.load(self.registry, guard=ds.local_path)
        portfolio.select(cfg, self.registry.parent, self.binding["project"], self.binding["change"])
        with self.locked(True) as fd:
            report, version = self.observe()
            rows = self._read(fd)
            current = self.view(report, version, rows)
            if item is not None:
                for old in rows:
                    if old["item"]["id"] == item["id"]:
                        require(old["item"] == item and old["origin"] == origin, "event ID reused")
                        return dict(current, write="ALREADY_RECORDED")
            require(current["cursor"] == cursor, "work or inputs changed, reopen task")
            if item is not None:
                if item["kind"] == "START":
                    require(object_key(item) in current["state"]["objects"], "unregistered object")
                    require(report["control"]["state"] != "PAUSED", "task paused")
                n = len(rows) + 1
                event = dict(schema=SCHEMA, binding=self.binding.copy(), n=n, previous=current["head"],
                             version=version, at=dt.datetime.now(dt.timezone.utc).isoformat(),
                             origin=origin, item=json.loads(encode(item)))
                rows.append(event)
                project(rows, version, _cache_key=self.folder)
                for when in {e["item"].get("effective_at") for e in rows} - {None}:
                    if instant(when) > instant(event["at"]):
                        project(rows, version, as_of=when)
                require(self.observe()[1] == version, "inputs changed during append")
                replace(self.folder, filename(n), event)
                os.fsync(fd)
            result = self.view(report, version, rows)
            checkpoint = dict(count=len(rows), head=result["head"])
            if rows:
                replace(self.folder, "checkpoint.json", checkpoint)
            replace(self.folder, "index.json", dict(**checkpoint, view_sha256=ds.digest(result["state"])))
            os.fsync(fd)
            return dict(result, index="MATCH", write="APPENDED" if item else "REBUILT")


def command(args, registry):
    if args and args[0] in ("drill", "drill-init", "drill-readonly"):
        from task_context import drill_command
        return drill_command(args, registry)
    if args == ["ask"]:
        from task_context import ask
        return ask(registry, json.load(sys.stdin, object_pairs_hook=ds.unique))
    require(len(args) == 3, "usage: project-work ask|ask-loop | PROJECT CHANGE show|at|event|append|adopt|rebuild")
    project_id, change, action = args
    log = Journal(registry, project_id, change)
    if action == "show":
        return log.show()
    require(action in ("append", "rebuild", "adopt", "at", "event"), "unknown operation")
    data = json.load(sys.stdin, object_pairs_hook=ds.unique)
    if action == "event":
        fields(data, "id head")
        key = portfolio.identifier(data["id"])
        view = log.show()
        require(ds.sha(data["head"]) == view["head"], "history changed, reopen task")
        row = next((r for r in view["state"]["history"] if r["id"] == key), None)
        require(row is not None, "event unavailable")
        return dict(schema=SCHEMA, binding=log.binding, head=view["head"], version=view["version"],
                    event=row, execution="NOT_GRANTED", release="UNKNOWN")
    if action == "at":
        require(isinstance(data, dict) and data and data.keys() <= {"as_of", "known_at"},
                "specify as_of or known_at")
        for value in data.values():
            instant(value)
        return log.show(**data)
    if action == "adopt":
        fields(data, "cursor approval")
        return log.adopt(data["cursor"], data["approval"])
    fields(data, "cursor item" if action == "append" else "cursor")
    if action == "append":
        validate(data["item"])
    return log.update(data["cursor"], data.get("item"))


def main(registry=None):
    try:
        registry = registry or ds.BASE / "portfolio.json"
        args = sys.argv[1:]
        if args == ["ask-loop"]:
            from task_context import ask_loop
            for result in ask_loop(registry, sys.stdin):
                print(result, flush=True)
            return 0
        result = command(args, registry)
        if args in (["ask"], ["drill"]):
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps(dict(schema=SCHEMA, error=str(exc) or type(exc).__name__, execution="NOT_GRANTED")))
        return 2
