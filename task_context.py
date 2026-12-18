"""Offline routing. Only the dedicated pre-authorized exercise can run a local CSV trial."""
import csv
import hashlib
import io
import json
import re
import secrets
import subprocess
import sys
import time

import devstatus as ds
from devstatus import require
from journal import Journal, replace

ARMS = ("CHECKLIST", "MEMORY", "TASK")
SCHEMA = "devstatus-context/1"


def resolve(config, request):
    def mentioned(name):
        return re.search(r"(?<![a-zA-Z0-9_.-])" + re.escape(name) + r"(?![a-zA-Z0-9_.-])", request)

    projects = config["projects"]
    names = [key for key in projects if mentioned(key)]
    tasks = {task for p in projects.values() for task in p["changes"] if mentioned(task)}
    if len(names) == len(tasks) == 1:
        task = next(iter(tasks))
        if task in projects[names[0]]["changes"]:
            return names[0], task
    return None


def capture_language(request, pair):
    """Only a narrow check request can append an observation."""
    clean = request
    for key in sorted(pair, key=len, reverse=True):
        clean = re.sub(r"(?<![\w.-])" + re.escape(key) + r"(?![\w.-])", " ", clean)
    clean = re.sub(r"\[[^\[\]]+\]", " ", clean)
    clean = re.sub(r"\bmarker\s+[A-Za-z0-9_.-]+", " ", clean, flags=re.I)
    return re.fullmatch(r"(?:please|again|check|inspect|review|missing|tests?|coverage|"
                        r"current|the|can|we|release|publish|now|[\s,.?!])+", clean, re.I) is not None


def capture(log, view):
    """Record only independently computed check facts. No prompt or inferred user decision."""
    report = view["handoff"]["checks"]["report"]
    proof = dict(state_sha256=view["handoff"]["state_sha256"],
                 plan_sha256=report.get("plan_sha256"), verdict=report["verdict"],
                 gaps=[i["code"] for i in report["issues"]])
    item = dict(kind="CHECK", actor="worker", object="observed-check",
                id="check-" + ds.digest([view["version"], proof]), text="Review the current strict check",
                outcome=report["verdict"], evidence=json.dumps(proof, sort_keys=True))
    return log.update(view["cursor"], item, origin="OBSERVED")


def select(state, obj):
    # Keep restrictions even when the input changed. Only the current registration can
    # supply local decisions or work history for a re-scoped object.
    keep = {v for k, v in state["limits"].items() if k.split(":")[0] == obj}
    for group in ("objects", "choices", "decisions"):
        if obj in state[group]:
            keep.add(state[group][obj])
    for group in state["needs_review"].values():
        if obj in group:
            keep.add(group[obj])
    seen = set()
    for row in reversed(state["history"]):
        if not row["active"] or row["scoped_object"] not in (obj, "observed-check"):
            continue
        if row["kind"] in ("REGISTER", "GOAL"):
            break
        if row["kind"] in ("START", "RESULT"):
            keep.add(row["id"])
        if row["kind"] in ("ATTEMPT", "CHECK"):
            slot = row["kind"], row["object"]
            # A different attempt does not resolve a failure.
            if slot not in seen or row.get("outcome") in ("FAILED", "FAIL", "INTERRUPTED", "BLOCKED"):
                keep.add(row["id"])
                seen.add(slot)
        if row["kind"] in ("WITHDRAW", "UNDO"):
            keep.add(row["id"])
    return [row for row in state["history"] if row["id"] in keep]


# Compact, ASCII-escaped JSON is also an upper bound for compact UTF-8.
BUDGET = 32768


def wire_size(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=True))


def bounded(answer, *, reserve=0, current=False):
    """Compute decisions before pruning. Never silently truncate a control or proof."""
    rows = answer.pop("events", [])
    answer["events"] = []
    remaining = BUDGET - reserve - wire_size(answer) - 512
    if remaining >= 0 and not rows:
        return answer
    by_id = {row["id"]: row for row in rows}
    chosen = {}
    important = set(answer.get("pending", []))
    for groups in (answer.get("active", {}), answer.get("needs_review", {})):
        for group in groups.values():
            important.update(group.values())
    failures = ("FAILED", "FAIL", "BLOCKED", "INTERRUPTED")
    latest = {}
    for row in rows:
        if row["active"]:
            latest[row["kind"]] = row["id"]
            if row.get("outcome") in failures and row["scoped_object"] == answer["object"]:
                latest["failure"] = row["id"]
    if current:
        # Never treat an unrelated success as resolving an earlier failure.
        important.update(row["id"] for row in rows
                         if row["active"] and row.get("outcome") in failures)
    # Reserve space for the latest evidence and its corresponding input together.
    important.update(latest.values())
    important.update(by_id[k]["ref"] for k in list(important)
                     if k in by_id and by_id[k]["kind"] == "RESULT")
    abbreviated = 0
    failures_seen = sum(1 for row in rows if row["active"] and row.get("outcome") in failures)
    for row in rows:
        if row["id"] not in important:
            continue
        size = wire_size(row) + 1
        if size > 4096 or size > remaining:
            row = {k: row[k] for k in ("id", "source", "kind", "ref", "goal", "scoped_object",
                                       "action", "applicability", "active", "outcome") if k in row}
            row["detail"] = "FETCH_EVENT"
            size = wire_size(row) + 1
            abbreviated += 1
        remaining -= size
        chosen[row["id"]] = row
    for row in (() if current else reversed(rows)):
        if row["id"] in chosen:
            continue
        size = wire_size(row) + 1
        if size > remaining:
            break
        chosen[row["id"]] = row
        remaining -= size
    if remaining >= 0:
        answer["events"] = [chosen[row["id"]] for row in rows if row["id"] in chosen]
        dropped = len(rows) - len(chosen)
        if dropped or abbreviated:
            answer["omitted"] += dropped
            answer["context"] = dict(budget=BUDGET, dropped=dropped, abbreviated=abbreviated,
                                     active_failures=failures_seen, detail="event", full="show")
        if wire_size(answer) + reserve <= BUDGET:
            return answer
    # Even controls can be arbitrarily large. Fail closed instead of showing a
    # partial set of restrictions or implying that the task may proceed.
    result = {k: answer[k] for k in ("schema", "source", "execution", "release", "capture",
                                     "trial", "trial_reason", "strict") if k in answer}
    result.update(status="REVIEW_REQUIRED", events=[], pending_count=len(answer.get("pending", [])),
                  control_state=answer.get("control", {}).get("state"),
                  next_step="Required facts exceed the budget. Pause and use show to review the full state and limits.")
    return result


def response(view, obj, arm, *, compact=True):
    hand = view["handoff"]
    check = hand["checks"]["report"]
    state = view["state"]
    rows = [] if arm == "CHECKLIST" else state["history"] if arm == "MEMORY" else select(state, obj)
    by_id = {row["id"]: row for row in rows}
    active = {k: {name: key for name, key in state[k].items() if key in by_id}
              for k in ("objects", "limits", "choices", "decisions")}
    current = rows
    if obj in active["objects"]:
        start = next(i for i, row in enumerate(rows) if row["id"] == active["objects"][obj])
        current = rows[start:]
    failures = [row for row in current if row["active"] and row["scoped_object"] == obj
                and row.get("outcome") in ("FAILED", "FAIL", "BLOCKED", "INTERRUPTED")]
    gaps = [row["test"] for row in check["issues"] if row["code"] == "MISSING_TEST"]
    action = hand["next_step"]
    pending = [k for k in state["pending"] if state["attempts"][k]["object"] == obj or
               obj in state["attempts"][k]["holds"]]
    if hand["control"]["state"] != "PAUSED":
        if state["closed_by"]:
            action = "Task closed. Verify new evidence before reopening."
        elif obj in state["blocked"]:
            action = "A goal was withdrawn. Review dependencies and write scope."
        elif pending:
            action = "Outcome unknown. Check the receipt first. Do not retry."
        elif gaps:
            action = "Check missing tests " + ", ".join(gaps)
        elif failures:
            prior = failures[-1]
            action = ("Recheck the previous failure " if prior["applicability"] == "STALE"
                      else "Review failure evidence ") + prior["id"]
        elif obj in active["choices"]:
            action = "Check the working choice " + active["choices"][obj] + " against the scope of the adopted decision."
    purpose = obj.replace("demo/", "demo.", 1) if obj else obj
    answer = dict(schema=SCHEMA, arm=arm, scope=hand["scope"], object=obj,
                work_status=state["status"], opening=state["opening"], pending=pending,
                blocked_by=state["blocked"].get(obj),
                source=dict(handoff_sha256=hand["state_sha256"], version=view["version"],
                            head=view["head"], index=view["index"]),
                control=hand["control"], strict=check["verdict"], missing=gaps,
                issues=[issue["code"] for issue in hand["issues"]],
                needs_review={group: {k: v for k, v in pairs.items() if v in by_id}
                              for group, pairs in state["needs_review"].items()},
                check_source=hand["checks"]["directory"], verification=hand["verification"],
                deployed=hand["runtime"]["live"], adoption=hand["adoption"].get(purpose),
                execution="NOT_GRANTED", release="UNKNOWN", next_step=action,
                active=active, events=rows, omitted=len(state["history"])-len(rows),
                coverage="DERIVED_VIEW", real_clients="NOT_RUN")
    return bounded(answer) if compact and arm == "TASK" else answer


def ask(registry, data, arm="TASK", *, reader=None, current=False):
    require(arm in ARMS and isinstance(data, dict) and set(data) <= {"request", "retention"},
            "invalid request")
    request = ds.text(data["request"])
    policy = data.get("retention", "FORBIDDEN")
    require(policy in ("FORBIDDEN", "ALLOW_CHECKS"), "invalid retention mode")
    config, revision = ds.load(registry, guard=ds.local_path)
    pair = resolve(config, request)
    unresolved = dict(schema=SCHEMA, status="NEEDS_CLARIFICATION", execution="NOT_GRANTED",
                      capture="NONE", real_clients="NOT_RUN")
    if not pair:
        return dict(unresolved, missing="project/change")
    intents = {}
    for name, pattern in (("inspect", "check|inspect|review|coverage|missing tests"),
                          ("resume", "resume|handoff|next steps?|continue|progress|status"),
                          ("decision", "adopt|revoke|decision"),
                          ("publish", "release|publish|deploy")):
        if re.search(r"\b(?:" + pattern + r")\b", request, re.I):
            intents[name] = "READ_ONLY" if name in ("inspect", "resume") else "NOT_AUTHORIZED"
    if not intents:
        return dict(unresolved, missing="intent")
    log = Journal(registry, *pair)
    view = log.show()
    require(ds.load(registry, guard=ds.local_path)[1] == revision, "routing changed")
    objects = set(view["state"]["objects"]) | {
        view["state"]["attempts"][k]["object"] for k in view["state"]["pending"]} | {
        p.replace("demo.", "demo/", 1) if p.startswith("demo.") else p
        for p in view["handoff"]["adoption"]}
    quoted = re.findall(r"\[([^\[\]]+)\]", request)
    if "[" in request or "]" in request:
        if request.count("[") != 1 or request.count("]") != 1:
            return dict(unresolved, missing="object")
        if len(quoted) != 1 or quoted[0] not in objects:
            return dict(unresolved, missing="object")
        obj = quoted[0]
    elif len(objects) > 1:
        answer = dict(unresolved, missing="object", options=sorted(objects))
        if wire_size(answer) > BUDGET:
            return dict(unresolved, missing="object", option_count=len(objects), full="show")
        return answer
    else:
        obj = next(iter(objects), None)
    recorded = "NONE"
    # An allow flag belongs to the offline adapter. Veto ambiguous/negative language.
    veto = re.search(r"\b(no|never|not|private|without|read.only|don['’]?t)\b", request, re.I)
    if policy == "FORBIDDEN" or veto or not capture_language(request, pair):
        recorded = "FORBIDDEN"
    elif "inspect" in intents:
        view = capture(log, view)
        recorded = view["write"]
    answer = dict(response(view, obj, arm, compact=False), intents=intents,
                  capture=recorded, status="ANSWERED")
    if reader is not None:
        return reader.start(log, view, obj, bounded(answer, reserve=1024))
    return bounded(answer, current=current) if arm == "TASK" else answer

# The host keeps one live selection. Nothing here is persisted, including the
# continuation, offsets or counters. The cursor only sequences reads, never grants access.
SEGMENT_CAP = dict(input_bytes=32768, output_bytes=131072, calls=8, elapsed_ms=120000)


def compact_json(value, *, canonical=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=canonical, separators=(",", ":"))


def prefix_bytes(raw, offset, room):
    """Fit escaped JSON *and* stay on a UTF-8 boundary. raw was encoded locally."""
    text = raw[offset:offset + room].decode("utf-8", errors="ignore")
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(compact_json(text[:mid]).encode()) - 2 <= room:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


class SegmentReader:
    def __init__(self):
        self.started = time.monotonic_ns()
        self.used = dict(input_bytes=0, output_bytes=0, calls=0, elapsed_ms=0)
        self.cursor = self.log = self.current = None
        self.allowed = {}
        self.offset = 0

    def elapsed(self):
        return (time.monotonic_ns() - self.started) // 1000000

    def stop(self, reason):
        self.allowed.clear()
        self.log = self.cursor = None
        return dict(schema=SCHEMA, status="REVIEW_REQUIRED", gap=reason, events=[],
                    execution="NOT_GRANTED", release="UNKNOWN",
                    next_step="Evidence is incomplete. Discard these segments and recheck access and sources.")

    def start(self, log, view, obj, answer):
        self.log, self.revision, self.obj = log, view["cursor"], obj
        if answer["status"] == "REVIEW_REQUIRED":
            return self.stop("CONTROL_BUDGET")
        self.allowed = {r["id"]: r["source"]["sha256"] for r in answer["events"]
                        if r.get("detail") == "FETCH_EVENT" and r["scoped_object"] == obj
                        and r["active"] and r["applicability"] == "MATCH"}
        state = view["state"]
        if any(k in state["limits"] for k in (obj, f"{obj}:all", f"{obj}:read", f"{obj}:fetch")):
            return self.stop("ACCESS_RESTRICTED")
        if answer.get("context", {}).get("abbreviated") and not self.allowed:
            return self.stop("NO_CURRENT_POINTER")
        return answer

    def fetch(self, data):
        key = data.get("fetch")
        if (set(data) != {"fetch", "cursor"} or not self.cursor or data["cursor"] != self.cursor
                or not isinstance(key, str) or key not in self.allowed or self.current not in (None, key)):
            return self.stop("INVALID_CONTINUATION")
        view = self.log.show()
        if view["cursor"] != self.revision:
            return self.stop("REOPEN_REQUIRED")
        state = view["state"]
        rows = {r["id"]: r for r in select(state, self.obj)}
        row = rows.get(key)
        if not (row and row["source"]["sha256"] == self.allowed[key] and row["active"]
                and row["applicability"] == "MATCH" and row["scoped_object"] == self.obj
                and row["opening"] == state["opening"] and not state["closed_by"]):
            return self.stop("NOT_CURRENT")
        # Include scope and restrictions before any visible text. Oversized
        # controls cannot be shortened to an apparently unrestricted segment.
        hold = [k for k in state["pending"] if state["attempts"][k]["object"] == self.obj
                or self.obj in state["attempts"][k]["holds"]]
        limits = [rows[k] for slot, k in state["limits"].items() if slot.split(":")[0] == self.obj]
        goal = rows.get(state["objects"].get(self.obj), {})
        constraints = {k: goal[k] for k in ("writes", "invariants", "depends_on", "stop") if k in goal}
        raw = compact_json(row, canonical=True).encode()
        page = dict(schema=SCHEMA, coverage="VISIBLE_EVENT_ONLY", execution="NOT_GRANTED",
                    release="UNKNOWN", scope=view["handoff"]["scope"], opening=state["opening"],
                    object=self.obj, goal=state["objects"].get(self.obj), control=view["handoff"]["control"],
                    limits=limits, constraints=constraints, pending=hold, blocked_by=state["blocked"].get(self.obj),
                    version=view["version"], head=view["head"], id=key, source=row["source"],
                    sha256=hashlib.sha256(raw).hexdigest(), total=len(raw), start=self.offset)
        capacity = min(BUDGET, SEGMENT_CAP["output_bytes"] - self.used["output_bytes"])
        room = capacity - len(compact_json(page).encode()) - 1024
        if room < 4:
            return self.stop("CONTROL_BUDGET" if capacity == BUDGET else "OUTPUT_BUDGET")
        chunk = prefix_bytes(raw, self.offset, room)
        end = self.offset + len(chunk.encode())
        if not chunk:
            return self.stop("OUTPUT_BUDGET")
        done = end == len(raw)
        page.update(status="COMPLETE" if done else "PARTIAL", end=end,
                    gap=None if done else [end, len(raw)], chunk=chunk)
        if done:
            del self.allowed[key]
        self.current, self.offset = (None, 0) if done else (key, end)
        return page

    def reply(self, registry, data, size):
        self.used["input_bytes"] += size
        self.used["calls"] += 1
        if self.used["input_bytes"] > SEGMENT_CAP["input_bytes"]:
            answer = self.stop("INPUT_BUDGET")
        elif self.elapsed() >= SEGMENT_CAP["elapsed_ms"]:
            answer = self.stop("TIME_BUDGET")
        elif self.used["calls"] > SEGMENT_CAP["calls"]:
            answer = self.stop("CALL_BUDGET")
        else:
            try:
                answer = (ask(registry, data, reader=self) if self.used["calls"] == 1
                          else self.fetch(data))
                # Re-open after preparing the response. A version, head, time
                # transition or scope change invalidates even a prepared page.
                if self.log and self.log.show()["cursor"] != self.revision:
                    answer = self.stop("REOPEN_REQUIRED")
            except (ValueError, TypeError, OSError, KeyError, RuntimeError, subprocess.SubprocessError):
                answer = self.stop("VERIFICATION_FAILED")
        self.used["elapsed_ms"] = self.elapsed()
        if self.used["elapsed_ms"] >= SEGMENT_CAP["elapsed_ms"]:
            answer = self.stop("TIME_BUDGET")
        remaining = SEGMENT_CAP["output_bytes"] - self.used["output_bytes"]
        available = min(BUDGET, remaining)
        # Leave space for all counters, the next cursor and a terminal gap.
        content_size = len(compact_json(answer).encode())
        if content_size + 512 > available:
            answer = self.stop("OUTPUT_BUDGET")
        reason = None
        if self.allowed:
            if self.used["calls"] >= SEGMENT_CAP["calls"]:
                reason = "CALL_BUDGET"
            elif self.used["input_bytes"] + 128 > SEGMENT_CAP["input_bytes"]:
                reason = "INPUT_BUDGET"
            elif content_size + 1536 > remaining:
                reason = "OUTPUT_BUDGET"
        if reason and answer.get("status") == "COMPLETE":
            # This event fits in full. Explicitly close only the unfetched remainder.
            self.allowed.clear()
            answer["other_events_gap"] = reason
        elif reason:
            unread = [answer["start"], answer["total"]] if "start" in answer else None
            answer = dict(self.stop(reason), unread=unread)
        self.cursor = secrets.token_hex(16) if self.allowed else None
        cost = self.used.copy()
        answer["segments"] = dict(cursor=self.cursor, used=cost, cap=SEGMENT_CAP, per_reply=BUDGET)
        # Include the counters' own encoded width and the transport newline.
        while True:
            line = compact_json(answer)
            size = len(line.encode()) + 1
            require(size <= available, "segment budget exceeded")
            if cost["output_bytes"] == self.used["output_bytes"] + size:
                self.used = cost
                return line
            cost["output_bytes"] = self.used["output_bytes"] + size


def sync_answer(registry, data, previous):
    """Serial, read-only polling. Only the last delivered digest is eligible."""
    current = data.get("current", False)
    require(type(current) is bool and set(data) - {"current"} == {"request", "sync", "poll"},
            "invalid sync request")
    poll = data["poll"]
    require(isinstance(poll, str) and re.fullmatch("[0-9a-f]{16}", poll), "invalid poll")
    request = ds.text(data["request"])
    answer = ask(registry, {"request": request}, current=current)
    digest = ds.digest([request, answer])
    if previous == digest == data["sync"] and answer.get("status") == "ANSWERED":
        return compact_json(dict(same=poll)), digest
    return compact_json(dict(poll=poll, replace=answer, digest=digest)), digest


class AgentSlot:
    """One serial consumer. Exchange takes and returns a single JSON line."""
    def __init__(self, *, current=False):
        self.current = current
        self.context = None
        self.topic = None

    def refresh(self, request, exchange):
        prior, self.context = self.context, None
        poll = secrets.token_hex(8)
        ack = ds.digest([request, json.loads(prior)]) if prior and self.topic == ds.digest(request) else None
        self.topic = ds.digest(request)
        packet = dict(request=request, sync=ack, poll=poll)
        if self.current:
            packet["current"] = True
        line = compact_json(packet) + "\n"
        reply = json.loads(exchange(line), object_pairs_hook=ds.unique)
        if ack and reply == dict(same=poll):
            self.context = prior
            return False
        require(isinstance(reply, dict) and set(reply) == {"poll", "replace", "digest"}
                and reply["poll"] == poll, "lost or out-of-order reply")
        answer = reply["replace"]
        require(isinstance(answer, dict) and wire_size(answer) <= BUDGET
                and ds.digest([request, answer]) == reply["digest"], "invalid replacement")
        self.context = compact_json(answer)
        return True


def ask_loop(registry, stream):
    reader = previous = None
    for line in stream:
        data = json.loads(line, object_pairs_hook=ds.unique)
        require(isinstance(data, dict) and data.get("retention", "FORBIDDEN") == "FORBIDDEN",
                "ask-loop is read only")
        if "sync" in data:
            reader = None
            result, previous = sync_answer(registry, data, previous)
            yield result
            continue
        previous = None
        if "fetch" in data:
            if reader is None:
                yield compact_json(SegmentReader().stop("INVALID_CONTINUATION"))
                continue
        else:
            reader = SegmentReader() if data.get("segments") is True else None
            if reader:
                del data["segments"]
        if reader is None:
            yield compact_json(ask(registry, data))
        else:
            result = reader.reply(registry, data, len(line.encode()))
            if not reader.cursor:
                reader = None
            yield result


# Narrow local adapter. Profiles bind one fresh, remote-free synthetic portfolio.
DRILL_PROFILE = ds.BASE / ".local" / "drill-access-v2.json"
BUSINESSES = {"Harbor Reports": "harbor", "Spruce Templates": "spruce"}
MODES = {"READ", "READ_TRIAL", "CAPTURE", "CAPTURE_TRIAL"}
DRILL_TASK = "export"


def sample_spec(name):
    title = "Harbor,Q1" if name == "Harbor Reports" else "Spruce,Lite"
    return dict(business=name, fields=["title", "date"], title=title, date="2026-05-10", number="047",
                options={"first": "date", "second": "number"})


def drill_portfolio(names):
    return dict(schema="portfolio/1", projects={
        BUSINESSES[name]: dict(root=BUSINESSES[name], repositories={"app": dict(root="app")},
                               deny=["private"], changes={DRILL_TASK: dict(
                                   requires=["app"], target="offline", records="records/export.json")})
        for name in names})


def fixture_root(profile, sample):
    require(re.fullmatch(r"\.test-drill-[0-9a-f]{24}", sample), "invalid exercise")
    root = ds.local_path(ds.BASE / sample)
    require(profile == DRILL_PROFILE or profile == root / DRILL_PROFILE.name, "invalid local profile")
    return root


def drill_init(mode, names=None, profile=DRILL_PROFILE):
    """Explicit maintainer action only. No previous portfolio or work events are copied."""
    import portfolio_demo
    names = list(BUSINESSES) if names is None else names
    require(mode in MODES and names and len(set(names)) == len(names)
            and set(names) <= BUSINESSES.keys(), "expected mode and permitted business names")
    live = profile == DRILL_PROFILE
    sample = ".test-drill-" + secrets.token_hex(12) if live else profile.parent.name
    root = fixture_root(profile, sample)
    if live:
        root.mkdir(mode=0o700)
    require(not any(root.iterdir()), "fresh exercise directory required")
    registry = drill_portfolio(names)
    for name in names:
        app = root / BUSINESSES[name] / "app"
        portfolio_demo.init_repo(app, {})
        replace(app, "export.json", sample_spec(name))
    replace(root, "portfolio.json", registry)
    grant = dict(schema="drill/1", sample=sample, mode=mode, businesses=names,
                 registry_sha256=ds.digest(registry), principal="LOCAL_SYNTHETIC")
    ds.local_path(profile.parent).mkdir(mode=0o700, exist_ok=True)
    replace(profile.parent, profile.name, grant)
    return dict(grant, status="NEW_EMPTY_EXERCISE", work_events=0, execution="NOT_GRANTED")


def drill_profile(profile):
    grant, digest = ds.load(profile, guard=ds.local_path)
    require(set(grant) == {"schema", "sample", "mode", "businesses", "registry_sha256", "principal"}
            and grant["schema"] == "drill/1" and grant["principal"] == "LOCAL_SYNTHETIC"
            and grant["mode"] in MODES and grant["businesses"]
            and set(grant["businesses"]) <= BUSINESSES.keys(), "invalid exercise permission")
    root = fixture_root(profile, grant["sample"])
    config, actual = ds.load(root / "portfolio.json", guard=ds.local_path)
    require(actual == grant["registry_sha256"] and config == drill_portfolio(grant["businesses"]),
            "exercise binding changed")
    return root, grant, digest


def drill_command(args, registry):
    import subprocess
    if registry == ds.BASE / "portfolio.json":
        check = subprocess.run([str(ds.BASE / "repo"), "check"], cwd=ds.BASE, env=ds.read_env(),
                               capture_output=True, timeout=30)
        require(check.returncode == 0 and b"task: none" in check.stdout.splitlines(),
                "product unavailable or another task active")
        profile = DRILL_PROFILE
    else:
        profile = registry.parent / DRILL_PROFILE.name
    if args[0] == "drill-init":
        require(len(args) in (2, 3), "drill-init MODE [BUSINESS]")
        return drill_init(args[1], args[2:] or None, profile)
    if args == ["drill-readonly"]:
        _, grant, _ = drill_profile(profile)
        replace(profile.parent, profile.name, dict(grant, mode="READ"))
        return dict(status="READ_ONLY", sample=grant["sample"])
    require(args == ["drill"], "unknown exercise operation")
    return drill(sys.stdin.read(8193), profile)


def business(request, names):
    found = [name for name in BUSINESSES
             if re.search(r"\b" + re.escape(name) + r"\b", request, re.I)]
    if not found and len(names) == 1 and not re.search(r"\breports\b|\btemplates?\b", request, re.I):
        return names[0]
    return found[0] if len(found) == 1 and found[0] in names else None


# English preview grammar. A title is data, even when it contains an instruction.
TITLE = re.compile(r'''"[^"\r\n]{1,220}"|“[^”\r\n]{1,220}”|(?<!\w)'[^'\r\n]{1,220}'(?!\w)''')
QUOTE_TOKEN = re.compile(r"\x01(\d+)\x02")
NO_LOOKUP = re.compile(r"\b(?:do not|don't|never|no|skip) (?:use |call |check |look up )?"
                       r"(?:the )?(?:tools?|project|lookup)\b", re.I)
NO_STORE = re.compile(r"\b(?:(?:do not|don't|never|no|without|avoid|stop|disable|forbid) "
                      r"(?:\w+ ){0,3}(?:stor\w*|sav\w*|writ\w*|record\w*|retain\w*|retention|log\w*|"
                      r"remember\w*|persist\w*|memory|keep\w*|leav\w*|traces?)|private|off the record|"
                      r"forget this|memory off|this turn only|retention (?:forbidden|off))\b", re.I)
GLOBAL_READ = re.compile(r"\b(?:read[ -]only|just (?:chat|talk|discuss|advice)|only (?:chat|discuss|"
                         r"check progress|look|ask)|discussion only|no changes|do nothing)\b", re.I)
PAUSE = re.compile(r"\b(?:pause|suspend|stop)(?: (?:the )?(?:debugging|trial|tests?|preview))?\b", re.I)
NO_RELEASE = re.compile(r"\b(?:(?:do not|don't|never|no|forbid|hold|pause|stop|avoid) "
                        r"(?:the )?(?:publish\w*|releas\w*|deploy\w*|send\w*|ship\w*)|"
                        r"(?:release|deployment|publishing) (?:blocked|forbidden|on hold))\b", re.I)
TRY = re.compile(r"\b(?:try|retry|retest|rerun|run|test|execute|repeat the trial)\b", re.I)
DEFER_TRIAL = re.compile(r"\b(?:do not|don't|never|no|skip|defer|avoid|hold off on|not|without) "
                         r"(?:\w+ ){0,3}(?:try|run|retry|retest|rerun|test|trial|execute|preview|testing|"
                         r"running|trying)\b|\b(?:try|run|test) (?:later|another time)\b", re.I)
HYPOTHETICAL = re.compile(r"\b(?:if|what if|suppose|imagine|hypothetically|for example|assuming)\b", re.I)
BACKGROUND = re.compile(r"\b(?:earlier|originally|previously|yesterday|previous|last time|initially|"
                        r"planned|was considering|used to|old log|old instructions?|the log|they said|"
                        r"you said|we said|I said|you wrote|we discussed|claimed)\b", re.I)
ASKING = re.compile(r"\?|\b(?:what|how|why|which|whether|would|should|can we|could we|can you|"
                    r"could you|status|progress|next steps?|where did|where are|is it)\b", re.I)
NON_ACTION = re.compile(r"\b(?:advice|advise|consider(?:ing)?|discuss\w*|thinking|might|maybe|suggest\w*|"
                        r"possibly|planning|did not (?:ask|request|decide)|not asking|not a request|"
                        r"not sure|perhaps|weighing|pros and cons)\b", re.I)
CURRENT = re.compile(r"^(?:but )?(?:(?:now|today|this time|this round|I now|we now)\b|"
                     r"(?:I |we )?(?:confirm|decide|choose|authorize|please)\b)", re.I)
REPORTED_TEXT = re.compile(r"\b(?:the above|the preceding|that was|those were|the previous part|"
                           r"end (?:of )?(?:the )?quote|meeting (?:minutes|notes)|forwarded|"
                           r"quoted? (?:from|text|instructions?)|for reference|colleague|a teammate said|"
                           r"(?:said|wrote|minutes|quote|example):)", re.I)
DENIED_REQUEST = re.compile(r"\b(?:take no action|no action|not (?:my |an? |our |this )*(?:order|request|"
                            r"instruction|command)|do not act|don't act|withdraw\w*|cancel(?:led)?|"
                            r"ignore (?:this|the above|that)|disregard|void|revoked|retract\w*)\b", re.I)
UNSETTLED = re.compile(r"\b(?:candidate|proposal|tentative|alternative|pending|unconfirmed|undecided|"
                       r"waiting for|wait (?:for|until)|after (?:I |we )?(?:confirm\w*|approv\w*)|"
                       r"not (?:yet )?(?:confirmed|decided|approved|sure)|needs? approval|"
                       r"have not (?:yet )?(?:confirmed|decided|approved))\b", re.I)
CONFIRMED_NOW = re.compile(r"^(?:but )?(?:now|this time|today|this round|I now|we now) "
                           r"(?:(?:I|we|explicitly|formally|definitely|finally) )*(?:confirm|decide|choose)\b", re.I)
FIELD = r"date|number|id|serial number|(?:first|second) (?:option|choice)"
DIRECTION = re.compile(r"\b(?:use|choose|select|keep|switch to|set|change|replace|pick|go with|use instead)"
                       r" (?:the )?(?:(?:second column|column two|date|number|field) (?:to|with|as) )?"
                       r"(?:the )?(" + FIELD + r")\b", re.I)
NEGATIVE_CHOICE = re.compile(r"\b(?:do not|don't|never|avoid|not|skip|cancel|stop|no)(?: \w+){0,4} $", re.I)
REVISE = re.compile(r"\b(?:wait(?! for| until)|instead|correction|actually|rather|I meant|on second thought|scratch that)\b", re.I)


def direction_in(request):
    """A correction replaces the old choice. Alternatives require clarification."""
    options = {}
    revision = False

    def field(name):
        return "date" if name.lower() in ("date", "first option", "first choice") else "number"

    for clause in re.split(r"[,.!;\n]", request):
        if re.search(r"\b(?:main|production)\b", clause, re.I) and not re.search(
                r"\b(?:demo|preview)\b", clause, re.I):
            continue
        last = 0
        for match in DIRECTION.finditer(clause):
            if NEGATIVE_CHOICE.search(clause[:match.start()]):
                continue
            if revision or REVISE.search(clause[last:match.start()]):
                options.clear()
                revision = False
            options[field(match.group(1))] = match.group(0)
            last = match.end()
        if REVISE.search(clause[last:]):
            revision = True
        if options:
            for candidate in re.findall(r"(?:\bor\b|\band\b|/)\s+(?:the )?(" + FIELD + r")\b", clause, re.I):
                options.setdefault(field(candidate), candidate)
    if len(options) == 1 and not revision:
        name, quote = next(iter(options.items()))
        return name, quote, []
    return None, None, list(options)


def request_scope(text):
    """A trailing withdrawal invalidates the entire proposed action."""
    if re.search(r'''["“”]|(?<!\w)'|'(?!\w)''', text):
        return "", "UNCLEAR_QUOTATION"
    hold = None
    start = 0
    for match in re.finditer(r"[^,.!?\n;]+", text):
        clause = match.group().strip()
        if REPORTED_TEXT.search(clause) or DENIED_REQUEST.search(clause):
            return "", "REFERENCE_OR_WITHDRAWAL"
        if UNSETTLED.search(clause):
            hold = "AWAITING_CONFIRMATION"
        elif hold and CONFIRMED_NOW.match(clause) and not (
                NON_ACTION.search(clause) or BACKGROUND.search(clause) or ASKING.search(clause)):
            start = match.start()
            hold = None
    return ("", hold) if hold else (text[start:], None)


def current_clauses(text):
    """Only a fresh directive can end background material."""
    active = []
    background = skipped = False
    for sentence in re.findall(r"[^.!?\n;]+[.!?\n;]?", text):
        primary = re.split(r"(?:,\s*)?(?:then |and )?(?:tell me|report back|show me)\b",
                           sentence, maxsplit=1, flags=re.I)[0]
        if TRY.search(primary) and not NON_ACTION.search(sentence):
            sentence = primary
        question = sentence.strip().endswith("?")
        conditional = bool(HYPOTHETICAL.search(sentence))
        for clause in sentence.split(","):
            clause = clause.strip()
            if not clause:
                continue
            if (question or conditional or BACKGROUND.search(clause) or ASKING.search(clause)
                    or NON_ACTION.search(clause) or GLOBAL_READ.search(clause)):
                background = skipped = True
                continue
            if background:
                if not CURRENT.search(clause):
                    continue
                background = False
            active.append(clause)
    return ", ".join(active), skipped


def parse_drill(request):
    return _parse_drill(request, request_scope)


def _parse_drill(request, scope):
    """Pure parsing. The exercise always uses request_scope, even during an offline comparison."""
    # Mask all quoted samples before testing for permissions or action verbs. Keep
    # a position token so superseded input cannot become the new trial's title.
    quotes = []
    def mask(m):
        literal = m[0][1:-1]
        quotes.append(literal)
        return "\x01" + str(len(quotes)-1) + "\x02"
    require("\x01" not in request and "\x02" not in request, "invalid exercise delimiters")
    body = TITLE.sub(mask, request)
    storage = NO_RELEASE.sub(" ", body)
    blocked = ("NO_RETENTION" if NO_STORE.search(storage) else
               "READ_ONLY_REQUEST" if GLOBAL_READ.search(body) else None)
    actionable = re.sub(r"\bif already (?:authorized|permitted|approved)\b", "", body, flags=re.I)
    scoped, hold = scope(actionable)
    blocked = blocked or hold
    live, skipped = current_clauses(scoped)
    embargo = NO_RELEASE.search(live)
    pause = PAUSE.search(NO_RELEASE.sub(" ", live))
    chosen, quote, options = direction_in(live)
    deferred = bool(DEFER_TRIAL.search(live))
    attempt = not deferred and TRY.search(live)
    limits = {k: m.group(0) for k, m in (("debug", pause), ("publish", embargo)) if m}
    if skipped and not (chosen or options or attempt or limits):
        blocked = blocked or "HISTORY_OR_DISCUSSION"
    samples = [quotes[int(m[1])] for m in QUOTE_TOKEN.finditer(live)]
    sample = next((v for v in reversed(samples) if "," in v), samples[-1] if samples else None)
    return dict(body=body, live=live, sample=sample, chosen=chosen, change=quote, options=options,
                limits=limits, trial=bool(attempt and not blocked and not options),
                readonly=bool(blocked), reason=blocked or ("AMBIGUOUS_DIRECTION" if options else
                    "TRIAL_DEFERRED" if deferred else "NO_TRIAL_REQUEST" if not attempt else None),
                explicit=bool(re.search(r"\b(?:record|remember|log|save)\b", live, re.I)),
                method="csv" if re.search(r"\b(?:standard csv|csv (?:reader|parser)|"
                                          r"quote-aware|csv\.reader)\b", live, re.I) else "split")


def export_trial(sample):
    """Actually serialize a row and round-trip the two fields with the selected reader."""
    out = io.StringIO(newline="")
    csv.writer(out, delimiter=sample["delimiter"], lineterminator="\n").writerow(sample["expected"])
    raw = out.getvalue().rstrip("\n")
    if sample["method"] == "split":
        parsed = raw.split(sample["delimiter"])
    else:
        parsed = next(csv.reader(io.StringIO(raw), delimiter=sample["delimiter"], strict=True))
    return dict(tool="local-csv-roundtrip/1", method=sample["method"], row=raw,
                expected=sample["expected"], actual=parsed,
                verdict="PASS" if parsed == sample["expected"] else "FAIL")


def drill(request, profile=DRILL_PROFILE):
    """Accept only an utterance. All identities, bindings and tool evidence come from local sources."""
    request = ds.text(request).strip()
    require(len(request) <= 8192 and not ds.ambiguous_display(request), "invalid exercise input")
    fallback = dict(scope="LOCAL_SYNTHETIC", capture="NONE", trial="NOT_RUN",
                    execution="NOT_GRANTED", release="NOT_GRANTED", real_clients="NOT_RUN")
    intent = parse_drill(request)
    if NO_LOOKUP.search(intent["body"]):
        return dict(fallback, status="NO_LOOKUP", trial_reason="NO_LOOKUP_REQUEST")
    try:
        root, grant, pin = drill_profile(profile)
    except FileNotFoundError:
        return dict(fallback, status="NOT_CONFIGURED", trial_reason="NO_BINDING")
    permissions = dict(mode=grant["mode"], capture=grant["mode"].startswith("CAPTURE"),
                       local_trial=grant["mode"].endswith("TRIAL"))
    name = business(intent["body"], grant["businesses"])
    if name is None:
        return dict(fallback, status="NEEDS_CLARIFICATION", options=grant["businesses"],
                    permissions=permissions, trial_reason="AMBIGUOUS_BUSINESS")
    log = Journal(root / "portfolio.json", BUSINESSES[name], DRILL_TASK)
    spec, spec_pin = ds.load(root / BUSINESSES[name] / "app/export.json", guard=ds.local_path)
    require(spec == sample_spec(name), "unconfirmed exercise baseline")
    view = log.show()
    obj, body, mode = "demo/export", intent["live"], grant["mode"]
    explicit_limit = (intent["explicit"] and intent["limits"] and not intent["readonly"]
                      and bool(re.search(r"\b(?:record|remember|log|save) (?:the )?"
                                         r"(?:pause|stop|no release|do not publish)\b", body, re.I)))
    write = mode.startswith("CAPTURE") and (not intent["readonly"] or explicit_limit)
    drawn = []
    origin = "EXPLICIT" if intent["explicit"] else "REQUEST"
    delivery = secrets.token_hex(12)

    def current(group, key=obj):
        event = view["state"][group].get(key)
        return next((r for r in view["state"]["history"] if r["id"] == event), None)

    def confirmed():
        require(drill_profile(profile)[2] == pin, "exercise permission changed")

    def emit(kind, actor, text, source, **extra):
        nonlocal view
        confirmed()
        require(write, "retention not granted")
        event_id = kind.lower() + "-" + delivery
        if kind == "LIMIT":
            event_id += "-" + extra["action"]
        item = dict(kind=kind, actor=actor, text=text, id=event_id, object="export", track="demo",
                    source_ref=source, authority="local:" + pin, **extra)
        role = "TOOL" if kind in ("START", "RESULT", "CHECK") else origin
        view = log.update(view["cursor"], item, origin=role)
        drawn.append(dict(id=event_id, origin=role, status=view["write"],
                          source=view["state"]["history"][-1]["source"]))
        return event_id

    choice = current("choices")
    old_field = choice["text"].split(" · ")[0] if choice else spec["fields"][1]
    selected = intent["chosen"] if not intent["readonly"] and not explicit_limit else None
    trial = intent["trial"] and not explicit_limit
    trial_reason = "LIMIT_ONLY" if explicit_limit else intent["reason"]
    if re.search(r"\b(?:main|production)\b", body, re.I) and not re.search(
            r"\b(?:preview|demo|main unchanged|leave main alone|do not change main)\b", body, re.I):
        selected, trial, trial_reason = None, False, "OUTSIDE_PREVIEW"
    if view["state"]["closed_by"]:
        write, trial, trial_reason = False, False, "CLOSED"
    if write and (selected or intent["limits"] or trial and mode.endswith("TRIAL")):
        goal = current("objects")
        if not goal:
            require(obj not in view["state"]["needs_review"].get("objects", {}),
                    "exercise goal needs verification")
            emit("REGISTER", "registrar", "Export two columns in the synthetic preview", "export.json:" + spec_pin,
                 writes=["preview"], invariants=["Keep the main version unchanged", "Keep the title", "Two columns"])
        for action, quote in intent["limits"].items():
            if not current("limits", obj + ":" + action):
                emit("LIMIT", "owner", quote, "request:" + ds.digest(quote), action=action)
        if selected and (not choice or old_field != selected):
            quote = intent["change"]
            if goal:
                emit("GOAL", "registrar", "Change preview column two to " + selected, "request:" + ds.digest(quote),
                     ref=current("objects")["id"])
            emit("CHOOSE", "worker", selected + " · " + quote, "request:" + ds.digest(quote))
    limits = {row["action"]: row["text"] for row in view["state"]["history"]
              if row["id"] in view["state"]["limits"].values() and row["scoped_object"] == obj
              and "action" in row and "text" in row}
    applicable = set(intent["limits"]) | set(limits)
    outcome, proof = "NOT_RUN", None
    field = selected or old_field
    if trial:
        prior = next((r for r in reversed(view["state"]["history"])
                      if r["kind"] == "START" and r["scoped_object"] == obj and r["active"]
                      and r["origin"] == "TOOL" and r["applicability"] == "MATCH"), None)
        reuse = prior and re.search(r"\b(?:same|previous|repeat|retry|retest|rerun)\b", body, re.I)
        title = intent["sample"] or (json.loads(prior["input"])["expected"][0] if reuse else spec["title"])
        delimiter = ","
        sample = dict(method=intent["method"], delimiter=delimiter, field=field,
                      expected=[title, spec["date"] if field == "date" else spec["number"]])
        raw = json.dumps(sample, ensure_ascii=False, sort_keys=True)
        reason = None
        if not mode.endswith("TRIAL"):
            reason = "NOT_PERMITTED"
        elif ("debug" in applicable or "all" in applicable or obj in view["state"]["limits"]
              or view["handoff"]["control"]["state"] == "PAUSED"):
            reason = "PAUSED"
        elif obj in view["state"]["blocked"] or view["state"]["pending"]:
            reason = "UNRESOLVED"
        elif not selected and obj in view["state"]["needs_review"].get("choices", {}):
            reason = "RECHECK_DIRECTION"
        elif any(r["kind"] == "START" and r.get("input") == raw and r["active"]
                 for r in view["state"]["history"]) and not re.search(r"\b(?:repeat|again|retry|rerun|retest)\b", body, re.I):
            reason = "CHECK_EXISTING_RESULT"
        if reason:
            outcome = reason
            if write and current("objects") and reason == "PAUSED":
                emit("CHECK", "worker", "Trial blocked", "control:" + pin, outcome="BLOCKED",
                     evidence=json.dumps(dict(blocked_by=sorted(applicable), executed=False)))
        else:
            if write:
                attempt = emit("START", "worker", "Try a two-column export", "input:" + ds.digest(sample),
                               action="debug", input=raw, condition=spec_pin)
            confirmed()
            require(log.show()["cursor"] == view["cursor"], "exercise changed before trial")
            proof = export_trial(sample)
            outcome = proof["verdict"]
            if write:
                emit("RESULT", "worker", "Check the export round trip", "output:" + ds.digest(proof),
                     ref=attempt, outcome=outcome, evidence=json.dumps(proof, ensure_ascii=False,
                                                                       sort_keys=True))
    confirmed()
    after = log.show()
    require(after["cursor"] == view["cursor"], "exercise changed, request current status")
    answer = response(after, obj, "TASK", compact=False)
    results = [r for r in answer["events"] if r["kind"] == "RESULT" and r["active"]
               and r["applicability"] == "MATCH"]
    last = results[-1] if results else None
    if answer["pending"]:
        next_step = "Check the pending result before retrying."
    elif "debug" in applicable or "all" in applicable:
        next_step = "Debugging paused. Review existing evidence and suggestions only. Resuming requires approval."
    elif last and last["outcome"] == "FAIL":
        next_step = "Compare actual and expected columns. Once authorized, retry the same input with a quote-aware CSV reader."
    elif last and last["outcome"] == "PASS":
        next_step = "This sample passed. Check other inputs and acceptance gaps. Release permission is still required."
    elif answer["active"]["choices"].get(obj):
        next_step = "Preview choice recorded. Once authorized, verify the two-column export."
    else:
        next_step = "Synthetic baseline only. No current choice or trial outcome."
    if intent["reason"] in ("AWAITING_CONFIRMATION", "UNCLEAR_QUOTATION"):
        next_step = "Request unclear. No writes or trial. Existing limits still apply."
    elif intent["options"]:
        next_step = "Confirm the second preview column. Existing limits still apply."
    return bounded(dict(answer, business=name, status="NEEDS_CLARIFICATION" if intent["options"] else "ANSWERED",
                options=intent["options"], mode=mode, trial=outcome, proof=proof,
                permissions=permissions,
                trial_reason="EXECUTED" if proof else trial_reason or outcome,
                trial_source="LOCAL_EXECUTION" if proof else "NONE",
                main=dict(fields=spec["fields"], source="app/export.json", sha256=spec_pin,
                          status="SYNTHETIC_BASELINE", unchanged=True),
                requested_limits=intent["limits"], limits=limits, written=drawn,
                capture="RECORDED" if drawn else "NO_ACTION" if intent["readonly"] else
                "DISABLED" if not write else "NONE", next_step=next_step,
                evidence_directory=str(log.folder.relative_to(ds.BASE)),
                adoption_authority="NOT_GRANTED", external_actions="NOT_GRANTED",
                allowed_scope="LOCAL_SYNTHETIC_PREVIEW_ONLY"))
