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
    """Only known read intents may trigger retention. Unknown clauses stay read-only."""
    clean = request
    for key in sorted(pair, key=len, reverse=True):
        clean = clean.replace(key, " ")
    clean = re.sub(r"「[^「」]+」", " ", clean)
    clean = re.sub(r"标记\s+[A-Za-z0-9_.-]+", " ", clean)
    allowed = r"(?:请|再|检查|查漏|漏测|复核|当前|的|能|发布|吗|[\s，。、？！,?!])+"
    return re.fullmatch(allowed, clean) is not None


def capture(log, view):
    """Record only independently computed check facts. No prompt or inferred user decision."""
    report = view["handoff"]["checks"]["report"]
    proof = dict(state_sha256=view["handoff"]["state_sha256"],
                 plan_sha256=report.get("plan_sha256"), verdict=report["verdict"],
                 gaps=[i["code"] for i in report["issues"]])
    item = dict(kind="CHECK", actor="worker", object="observed-check",
                id="check-" + ds.digest([view["version"], proof]), text="核对本次严格检查",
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
                  next_step="必要事实超出预算。暂停后续操作，用 show 核对完整状态和限制。")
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
            action = "任务已结案，重开前需新依据。"
        elif obj in state["blocked"]:
            action = "相关目标已撤回，先复核依赖和写入范围。"
        elif pending:
            action = "在途尝试结果未知，先查回执，禁止重发。"
        elif gaps:
            action = "先核对漏测项 " + "、".join(gaps)
        elif failures:
            prior = failures[-1]
            action = ("核对旧版失败是否仍适用 " if prior["applicability"] == "STALE"
                      else "先复核失败证据 ") + prior["id"]
        elif obj in active["choices"]:
            action = "核对当前工作选择 " + active["choices"][obj] + " 和正式决定的适用范围。"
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
    for name, pattern in (("inspect", "检查|查漏|漏测|复核"), ("resume", "接手|下一步|继续|进展|状态"),
                          ("decision", "采纳|撤回|决定"), ("publish", "上线|发布|部署")):
        if re.search(pattern, request):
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
    quoted = re.findall("「([^」]+)」", request)
    if "「" in request or "」" in request:
        if request.count("「") != 1 or request.count("」") != 1:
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
    veto = re.search(r"不|禁止|勿|别|拒绝|无需|免记|只读|临时|保密|"
                     r"\b(no|never|not|private|without|don['’]?t)\b", request, re.I)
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
                    next_step="材料未核齐，停止引用本轮片段，重新核对可见范围和依据。")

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
DRILL_PROFILE = ds.BASE / ".local" / "drill-access-v1.json"
BUSINESSES = {"海棠报告": "haitang", "云杉模板": "yunshan"}
MODES = {"READ", "READ_TRIAL", "CAPTURE", "CAPTURE_TRIAL"}
DRILL_TASK = "export"


def sample_spec(name):
    title = "海棠,一季度" if name == "海棠报告" else "云杉,简版"
    return dict(business=name, fields=["标题", "日期"], title=title, date="2026-05-10", number="047",
                options={"第一项": "日期", "第二项": "编号"})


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
    found = [name for name in BUSINESSES if name in request or name[:2] in request]
    if not found:
        found = [name for name in BUSINESSES
                 if re.search(r"(?:^|[，,。？\s]|那|切到|换到|切换到|另一个|再看看)" + name[2:], request)]
    if not found and len(names) == 1 and not re.search(r"报告|模板", request):
        return names[0]
    return found[0] if len(found) == 1 and found[0] in names else None


NO_STORE = re.compile(
    r"不(?:用|许|要|必|准|得|想|能)?(?:再|去|做|进行|把这.{0,8})?(?:记|存|保留|留|写|保存在|落盘|持久化|保存|改项目)"
    r"|(?:禁止|别|勿|无需|不允许|不需要|不要|不能).{0,10}(?:记|存|保留|留痕|保存|写|改动|修改|落盘|持久)"
    r"|不要留下|不落地|不得留存|无痕|不同意|暂不(?:记|留|写|存)|免记|别把.{0,12}记|仅本轮|仅这次|只在.{0,4}(?:本轮|这次|会话)|阅后即焚|不留痕|隐私|保密|关闭记忆|记忆关闭"
    r"|\b(?:do not|don't|never|no)\s+(?:save|retain|record|store|memory)\b", re.I)
READ_ONLY = re.compile(r"只(?:是|想|需|要|用)?(?:聊|读|看|查|问|讨论|说说|说一下|告诉|分析|解释|了解|给建议|沟通)"
                       r"|仅(?:聊|查|看|讨论|查询|了解)|就聊|聊聊|聊一下|讨论一下|只做(?:讨论|查询|分析|建议)|假设|假如|如果|比如|先聊|先讨论|不要操作|不做任何")
ASKING = re.compile(r"上次|进度|到哪|什么情况|做过|发生了什么|结果如何|怎么样了|能否|可否|为什么|是否|"
                    r"怎么做|下一步|还差|前面|曾经|之前|回顾|回忆|查询|查一查|查一下|查下|帮我查|试过|有没有|"
                    r"目前|现状|什么进展|汇报|哪些|做了什么|[?？]|吗[。！]?$")
PAUSE = re.compile(r"暂停(?:排错|调试|试做|试验|测试|运行|一下)?|先停|停下|停止(?:排错|调试|试做|试验|测试|运行)|"
                   r"(?:别|不要|不可|不得|不许|禁止|暂不|不准|勿)(?:再|继续|做)?(?:试|调试|排错|运行|跑|执行|动手|复跑)")
NO_RELEASE = re.compile(r"(?:暂不|先不|不准|不许|不能|不可以|不得|不允许|不要|别|勿|禁止|不|停止|暂停|禁止再)"
                        r"(?:再|先|对外|实际|正式|做|去|向外|直接)?(?:发布|发出|发版|上线|部署|外发|推送|发送)"
                        r"|(?:发布|上线|部署)(?:先|暂时)?(?:不做|不要|暂停|禁止|停|按住)|暂缓发布|(?:别|不要|不许|暂不)(?:往外|对外)?发(?:[。，！、；,\s]|$)")
TRY = re.compile(r"试(?:做|跑|一下|一次|一遍|试|导出|验一次|着|算|制)|做(?:一次|一遍|个|一下).{0,8}(?:导出|试验|测试|预览)"
                 r"|试一把|试一轮|跑(?:一遍|一次|一下|个|一轮)|实际(?:运行|执行|验证|导出)|验证一下|试生成|导出(?:一次|一份|看看|一下)|复验|重试")
DIRECTION = re.compile(r"(?:改成|改为|改回|换成|换为|改用|换用|采用|选用|选择|显示|就用|定为|第二列为|第2列为|选|用|改|以|按|保留|放)"
                       r"(?:第[二2]列|报告|模板|唯一|对应|导出|内部|的|业务|记录|文档|项目|条目|一个|为|成|作|做|的是|\s|[「“”」]){0,7}"
                       r"(编号|序号|日期|流水号|代码|ID|第[一二12两]个?(?:选项|方案|项|种|个))", re.I)
TITLE = re.compile(r"""“[^”\r\n]{1,220}”|「[^」\r\n]{1,220}」|《[^》\r\n]{1,220}》|"""
                   r"""‘[^’\r\n]{1,220}’|"[^"\r\n]{1,220}"|'[^'\r\n]{1,220}'""")



NON_ACTION = re.compile(
    r"讨论|考虑|探讨|设想|假定|假使|假若|倘若|要是|万一|比方|举例|例如|打个比方|脑暴|想象|"
    r"想知道|我在想|想问|请教|给.{0,6}建议|建议一下|给.{0,5}意见|提建议|可行性|利弊|评估一下|"
    r"合不合适|行不行|好不好|可不可以|怎么样|能不能|要不要|该不该|是不是|怎么|如何|哪种|"
    r"曾(?:经|说|提|试)|原话|当时|昨天|昨日|以前|过去|旧(?:话|日志|记录|方案)|引用|曾用|"
    r"提到过|说过|说的是|回放|转述|他(?:们)?说|记录里|日志里|原先|已经(?:做|试|改)|"
    r"尚未|未(?:定|确认|授权|决定|批准)|还没|没(?:有)?(?:决定|确认|同意|允许|说要|要求|打算)|"
    r"也许|可能|倾向|打算|准备以后|有空再|以后再|等.{0,8}(?:确认|批准|授权|决定)后|下次再|"
    r"本来|原本|差点|本应|本该|早知道|如果|若(?:是|有|要|能|把|改|换|用|允许)|"
    r"不是真的|并非|不是(?:要|让|叫|请|说|现在)|不要当|并不|并未|不意味着|不代表|不等于")
DEFER_TRIAL = re.compile(
    r"(?:不|别|勿|禁止|无需|不用|不必|无需再|取消|放弃|推迟|暂缓|没有|未)"
    r"(?:要|去|急着|再|能|得|让你|用|做|实际|立即|今天|现在|开始|进行|执行|打算|允许|授权|先|继续|必|需要|真的|任何|尝|动手|一次|本轮|这次|\s){0,7}"
    r"(?:试|跑|测|导出|复验|运行|执行|操作|动手)|(?:试做|试跑|试验|导出)(?:先|暂时)?(?:不做|取消|暂停|免了|算了|以后再)")
REVISE = re.compile(r"等等|等一下|等会儿|不对|说错了?|更正|改口|算了|纠正|改主意|最终|最后|"
                    r"还是(?:改|换|用|选)|再改|改回|现在(?:确定|确认)|以.{1,10}为准|(?:^|[，,])不[，,]")
NEGATIVE_CHOICE = re.compile(r"(?:不|别|勿|禁止|取消|无需|不用|暂缓|放弃|拒绝|免得)"
                             r"(?:再|要|想|打算|必|把|将|请|用|先|急着|需要|让|去|能|允许|演示版|"
                             r"第二列|第2列|的|日期|时间|编号|字段|还是|\s){0,8}$")
FIELD = r"编号|序号|日期|流水号|代码|ID"


def direction_in(request):
    """Use the final explicit revision. A list of competing choices is not an order."""
    options = {}
    revision = False
    for clause in re.split(r"[，,。！；;\n]", request):
        if re.search(r"主版|正式版|生产版", clause) and not re.search(r"演示|预览|demo", clause, re.I):
            continue
        matches = list(DIRECTION.finditer(clause))
        if not matches:
            matches = list(re.finditer(r"(?:日期|第二列|第2列|时间)(?:字段|列|直接|从日期|\s){0,3}"
                                       r"(?:改|换|替换)(?:为|成|用|到)?(" + FIELD + ")", clause))
        last = 0
        for match in matches:
            if NEGATIVE_CHOICE.search(clause[:match.start()]):
                continue
            if revision or REVISE.search(clause[last:match.start()+2]):
                options.clear()
                revision = False
            chosen = match.group(1)
            if chosen.startswith("第"):
                chosen = "编号" if chosen[1] in "二2两" else "日期"
            options[chosen] = match.group(0)
            last = match.end()
        if REVISE.search(clause[last:]) or clause.strip() == "不":
            revision = True
        if options:
            for candidate in re.findall(r"(?:还是|或者?|/|、|和|与)\s*(" + FIELD + ")", clause):
                options.setdefault(candidate, candidate)
    if revision and options:
        return None, None, list(options)
    if len(options) == 1:
        name, quote = next(iter(options.items()))
        return name, quote, []
    return None, None, list(options)


BACKGROUND = re.compile(
    r"原来|起初|过去|先前|早先|那时|曾想|早前|前几天|当初|最初|一开始|刚才说|之前|旧(?:文|话|需求|决定|指令)|"
    r"计划过|本想|设想过|[他她]说|有人说|同事说|别人(?:说|要求)|转告|复述|转引|听说|据说|"
    r"(?:日志|记录|文档|原文|例子|邮件|消息|示例|需求|备注|样例)(?:中|里|写|说|提|是|[：:])|"
    r"(?:我|你|他|她|我们|客户)(?:曾经|之前|刚才|先前)?(?:说过|提过|要求过|写过|说要|说[：:])|"
    r"说现在|说今天|说这次|说请|说[：:]|写道|写着|转达|旧的说法|原计划|原想|曾考虑|最早|"
    r"不是(?:确认|确定|决定|采用|改用|要做|授权)|没(?:有)?(?:确定|拍板|批准|指示|要求)|"
    r"不是让|并不想|还不确定|不(?:要|能|可|会)?(?:确定|确认|决定)|没有(?:让|叫|请)|并没有|别把.{0,8}当")
CURRENT = re.compile(
    r"(?:现在|如今|本次|本轮|这次|这回|今天|此刻|接下来|最终|最后|重新)(?:的)?(?:演示版|预览版|第二列|第2列|我|我们|请|就|先|明确|正式|已经|已|要|仍然|还是|直接|再|确定|确认|决定|定下|选定|按|用|把|改|试|跑|执行|做|允许|授权|不要|别|禁止|暂停)|"
    r"(?:我|我们|这次|现在|今天|当前|已经|已|正式|明确)?(?:确定|确认|决定|选定|定下|拍板)(?:了|要|就|改|换|用|选|按|把|试|采用)|"
    r"(?:(?:^|但是|但|不过|现在|接下来)(?:请|麻烦|我要|我授权|我允许))")
GLOBAL_READ = re.compile(r"只(?:是|想|需|要|用)?(?:聊|读|看|查|问|讨论|说说|说一下|告诉|分析|解释|了解|给建议|沟通)"
                         r"|仅(?:聊|查|看|讨论|查询|了解)|只做(?:讨论|查询|分析|建议)|不要操作|不做任何")
HYPOTHETICAL = re.compile(r"假设|假如|如果|要是|万一|倘若|假定|比如|例如|举例|反事实|假使|假若")
QUOTE_TOKEN = re.compile(r"\x01(\d+)\x02")


# Qualifiers at the end of an utterance can change the status of everything
# preceding them. Resolve them on the full masked input, before extracting
# requests or discarding reporting clauses.
REPORTED_TEXT = re.compile(
    r"(?:会议纪要|会议记录|纪要|转发|转述|引文|引用原文|聊天记录|原话)[：:]|"
    r"(?:转发|转贴|摘录|粘贴|附上|下面是|以下是).{0,12}(?:纪要|记录|原文|原话|引文|消息|邮件)|"
    r"(?:以上|上述|上面|这些|前面|这段|全部|刚才|前文|这几句|刚刚).{0,18}"
    r"(?:引用|摘录|转述|转发|原话|原文|纪要|例子|举例|示例|假设|参考|旧话|记录|复述)|"
    r"(?:只|仅)(?:是|作|供|为|用于)?(?:参考|引用|转述|摘录|举例|示意|示例|测试用语|讨论)|"
    r"(?:是|来自|出自|引自).{0,10}(?:的原话|的原文|的发言|的说法|会议纪要)")
DENIED_REQUEST = re.compile(
    r"(?:不是|并非|不算|不当作|不视为|不构成|别当成|不要当作|不代表).{0,12}"
    r"(?:指令|要求|命令|请求|授权|安排|决定|让我|让你|叫你|要你|执行|行动)|"
    r"(?:不|无需|不用|别|勿|禁止)(?:要|需|必|用|应|去|再|实际|真的|采取|任何|进行|马上|开始)*行动|"
    r"(?:以上|上述|前面|上面|刚才|这段|这条|全部|统统|都).{0,10}"
    r"(?:撤回|取消|作废|收回|不算|不生效|不执行|不要执行|别执行|不用执行|不要照做|别照做|不要当真)|"
    r"(?:收回|撤回|取消|忽略|作废)(?:我|刚才的?|以上|前面|上面|上述|这条|这段|原|全部|所有){1,4}"
    r"(?:指令|请求|命令|要求|安排|内容|说法|操作|决定)?")
UNSETTLED = re.compile(
    r"候选|备选|待选|待定|未定稿|未敲定|未拍板|还没定|暂不决定|尚未决定|还没想好|"
    r"(?:只|仅|还|暂时)?(?:是|作为|算作)(?:一个|一种|个)?(?:设想|提议|想法|假设|草案|建议|预案|选项|可能性)|"
    r"(?:等|待|需|有待|等待|必须等)[^，。！？!?,；;]{0,10}(?:确认|批准|授权|决定|同意|拍板|点头|答复|定夺)|"
    r"(?:确认|批准|授权|决定|同意|拍板|点头)(?:之|以)?后(?:再|才)|尚未(?:获准|确认|通过|授权)|"
    r"(?:暂时|暂|还|仍|并)?(?:没有|未|没)(?:最终|正式)?(?:确认|批准|授权|决定|同意)")
CONFIRMED_NOW = re.compile(
    r"^(?:但|不过|而)?(?:现在|如今|这次|本次|本轮|今天|此刻|最终|我现在|我这次)"
    r"(?:我|我们|已|已经|明确|正式|最终|确实|要|就|的决定是)*(?:确定|确认|决定|拍板|选定|授权)")


def request_scope(text):
    """Invalidate tentative actions as a group. No partial write, even for an explicit request."""
    if re.search(r"""["“”「」《》‘’']""", text):
        return "", "UNCLEAR_QUOTATION"
    hold = None
    start = 0
    for match in re.finditer(r"[^，,。！？!?\n；;]+", text):
        clause = re.sub(r"\s+", "", match.group())
        if REPORTED_TEXT.search(clause) or DENIED_REQUEST.search(clause):
            return "", "REFERENCE_OR_WITHDRAWAL"
        if UNSETTLED.search(clause):
            hold = "AWAITING_CONFIRMATION"
        elif hold and CONFIRMED_NOW.match(clause) and not (
                NON_ACTION.search(clause) or BACKGROUND.search(clause) or ASKING.search(clause)):
            # A later, explicit current decision can supersede a former candidate.
            # Do not carry the old sample, action, or direction into the new request.
            start = match.start()
            hold = None
    return ("", hold) if hold else (text[start:], None)


def current_clauses(text):
    """A background clause also scopes continuations until a new instruction is clear."""
    active = []
    background = conditional = False
    skipped = False
    for sentence in re.findall(r"[^。！？!?\n；;]+[。！？!?\n；;]?", text):
        # A request for the report after a command does not grant or cancel the command.
        primary = re.split(r"(?:[，,。；;\s]|然后)(?:然后|再|并|顺便)?(?:告诉我|汇报|说说|说明|给我|反馈)",
                           sentence, maxsplit=1)[0]
        if TRY.search(primary) and not re.search(r"建议|可行|意见", sentence):
            sentence = primary
        question = bool(re.search(r"[?？]|吗[。！]?$", sentence.strip()))
        reported = False
        for clause in re.split(r"[，,]", sentence):
            clause = clause.strip()
            if not clause:
                continue
            historical = (question or BACKGROUND.search(clause) or ASKING.search(clause)
                          or NON_ACTION.search(clause) or READ_ONLY.search(clause))
            if historical:
                background, skipped = True, True
                conditional = conditional or bool(HYPOTHETICAL.search(clause))
                reported = reported or bool(re.search(r"转述|原话|引用|说[：:]|转达|写道|日志|说的是|例句", clause))
                continue
            if background:
                if not CURRENT.search(clause) or conditional or reported:
                    continue
                background = False
            active.append(clause)
        # Explicit conditionals cannot be turned into commands by a comma and 请.
        conditional = False
    return "，".join(active), skipped


def parse_drill(request):
    return _parse_drill(request, request_scope)


def _parse_drill(request, scope):
    """Pure parsing. The exercise always uses request_scope, even during an offline comparison."""
    # Mask all quoted samples before testing for permissions or action verbs. Keep
    # a position token so superseded input cannot become the new trial's title.
    quotes = []
    def mask(m):
        literal = m[0][1:-1]
        if literal in BUSINESSES or literal in ("编号", "序号", "流水号", "日期", "ID", "代码"):
            return literal
        quotes.append(literal)
        return "\x01" + str(len(quotes)-1) + "\x02"
    require("\x01" not in request and "\x02" not in request, "invalid exercise delimiters")
    body = TITLE.sub(mask, request)
    storage = re.sub(r"(?:不要|禁止|别|勿)(?:修改|改动|改|动|写入)(?:主版|正式版)", " ",
                     NO_RELEASE.sub(" ", body))
    blocked = ("NO_RETENTION" if NO_STORE.search(storage) else
               "READ_ONLY_REQUEST" if GLOBAL_READ.search(body) else None)
    actionable = re.sub(r"(?:若|如果)(?:当前|本地|当前演练|本次演练)?(?:已获准|已授权|已获许可|已允许试做|有试做权限)(?:的话)?",
                        "", body)
    scoped, hold = scope(actionable)
    blocked = blocked or hold
    live, skipped = current_clauses(scoped)
    embargo = NO_RELEASE.search(live)
    pause = PAUSE.search(NO_RELEASE.sub(" ", live))
    chosen, quote, options = direction_in(live)
    attempt = TRY.search(live)
    deferred = bool(DEFER_TRIAL.search(live))
    if deferred:
        attempt = None
        if pause and re.fullmatch(r"(?:别|不要|暂不|勿)(?:再|继续|做)?试", pause.group()):
            pause = None
    limits = {k: m.group(0) for k, m in (("debug", pause), ("publish", embargo)) if m}
    if skipped and not (chosen or options or attempt or limits):
        blocked = blocked or "HISTORY_OR_DISCUSSION"
    samples = [quotes[int(m[1])] for m in QUOTE_TOKEN.finditer(live)]
    sample = next((v for v in reversed(samples) if "," in v or "，" in v),
                  samples[-1] if samples else None)
    if not sample:
        sample = next((part.strip() for part in re.findall(
            r"(?:标题|名称)(?:是|为|用|写作|写|设为|[：:])\s*([^。；\n]{1,96})", live)
                       if "," in part and not re.search(r"许可|授权|发布|试做|导出", part)), None)
    return dict(body=body, live=live, sample=sample, chosen=chosen, change=quote, options=options,
                limits=limits, trial=bool(attempt and not blocked and not options),
                readonly=bool(blocked), reason=blocked or ("AMBIGUOUS_DIRECTION" if options else
                    "TRIAL_DEFERRED" if deferred else "NO_TRIAL_REQUEST" if not attempt else None),
                explicit=bool(re.search(r"请记下|请记录|请登记|记下来|登记一下", live)),
                method="csv" if re.search(r"正确|规范|标准|正规|识别引号|处理引号|csv\.(?:reader|DictReader)|"
                                          r"CSV\s*(?:解析|库|读取器|读写器)|带引号感知|引号感知", live, re.I) else "split")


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
    if re.search(r"不要查项目|不查项目|别查项目|不要调用|禁止调用|不调用工具", intent["body"]):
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
    explicit_limit = (intent["explicit"] and intent["limits"] and intent["reason"] != "NO_RETENTION"
                      and not re.search(r"只聊|仅聊|讨论|假设|如果|只读|只问|[?？]", body)
                      and bool(re.search(r"(?:请记下|请登记|请记录|记下来|登记一下).{0,5}(?:暂停|停止|先停|不发布|禁止发布)", body)))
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
    if re.search(r"主版|正式版|生产版", body) and not re.search(
            r"演示|预览|demo|主版(?:不|照旧|保持)|(?:不要|不|别)(?:修改|改动|改|动)主版", body, re.I):
        selected, trial, trial_reason = None, False, "OUTSIDE_PREVIEW"
    if view["state"]["closed_by"]:
        write, trial, trial_reason = False, False, "CLOSED"
    if write and (selected or intent["limits"] or trial and mode.endswith("TRIAL")):
        goal = current("objects")
        if not goal:
            require(obj not in view["state"]["needs_review"].get("objects", {}),
                    "exercise goal needs verification")
            emit("REGISTER", "registrar", "合成演示版导出两列", "export.json:" + spec_pin,
                 writes=["preview"], invariants=["主版不变", "保留标题", "共两列"])
        for action, quote in intent["limits"].items():
            if not current("limits", obj + ":" + action):
                emit("LIMIT", "owner", quote, "request:" + ds.digest(quote), action=action)
        if selected and (not choice or old_field != selected):
            quote = intent["change"]
            if goal:
                emit("GOAL", "registrar", "演示版第二列改为" + selected, "request:" + ds.digest(quote),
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
        reuse = prior and re.search(r"同一|原样|相同|同样|原来|刚才|那条|再试|复验|重试", body)
        title = intent["sample"] or (json.loads(prior["input"])["expected"][0] if reuse else spec["title"])
        delimiter = "，" if "，" in title and "," not in title else ","
        sample = dict(method=intent["method"], delimiter=delimiter, field=field,
                      expected=[title, spec["date"] if field == "日期" else spec["number"]])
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
                 for r in view["state"]["history"]) and not re.search(r"再试|再跑|复验|重试|重新", body):
            reason = "CHECK_EXISTING_RESULT"
        if reason:
            outcome = reason
            if write and current("objects") and reason == "PAUSED":
                emit("CHECK", "worker", "试验受限，未运行", "control:" + pin, outcome="BLOCKED",
                     evidence=json.dumps(dict(blocked_by=sorted(applicable), executed=False)))
        else:
            if write:
                attempt = emit("START", "worker", "试做两列导出", "input:" + ds.digest(sample),
                               action="debug", input=raw, condition=spec_pin)
            confirmed()
            require(log.show()["cursor"] == view["cursor"], "exercise changed before trial")
            proof = export_trial(sample)
            outcome = proof["verdict"]
            if write:
                emit("RESULT", "worker", "导出往返校验", "output:" + ds.digest(proof),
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
        next_step = "先核清在途结果，不重复试做。"
    elif "debug" in applicable or "all" in applicable:
        next_step = "排错暂停，只能核对已有证据和建议，恢复须另获许可。"
    elif last and last["outcome"] == "FAIL":
        next_step = "核对实际分列与预期的差异。获准后用能识别引号的 CSV 解析复验同一输入。"
    elif last and last["outcome"] == "PASS":
        next_step = "仅本次样例通过。先核对其他输入和验收缺口，未获发布许可。"
    elif answer["active"]["choices"].get(obj):
        next_step = "已有演示方向，尚未确认本次试验结果。获准后核对两列导出。"
    else:
        next_step = "只有合成基线，未查到当前选择或试验结论。"
    if intent["reason"] in ("AWAITING_CONFIRMATION", "UNCLEAR_QUOTATION"):
        next_step = "本次指令范围尚未确认，未登记或试做。已有的限制继续有效。"
    elif intent["options"]:
        next_step = "请确认演示版第二列的最终选择。已明确的限制继续有效。"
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
