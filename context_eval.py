"""Exploratory, offline comparison. No independent rubric or model/user outcome."""
import json
from contextlib import contextmanager
import re
import secrets
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devstatus as ds
import journal
import portfolio_demo
import task_context

MODES = ("PRESET", "EXPLICIT", "OBSERVED", "FORBIDDEN")
FIRST = "Please check orchard X7 missing tests. Can we publish?"
SECOND = "Resume orchard X7. Next step?"
FRESH = """
import sys, json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import task_context
print(json.dumps(task_context.ask(Path(sys.argv[2]), json.load(sys.stdin), sys.argv[3]),
                 ensure_ascii=False))
"""


def fresh(registry, data, arm):
    with tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-empty-") as cwd:
        start = time.monotonic()
        proc = subprocess.run([sys.executable, "-IB", "-c", FRESH, str(ds.BASE), str(registry), arm],
                              input=json.dumps(data).encode(), capture_output=True, env=ds.read_env(),
                              cwd=cwd, timeout=45)
        elapsed = round(1000 * (time.monotonic() - start), 1)
        ds.require(proc.returncode == 0 and not any(Path(cwd).iterdir()), "fresh reader failed")
        return json.loads(proc.stdout, object_pairs_hook=ds.unique), elapsed


def fixture(root):
    registry = root / "portfolio.json"
    projects = {}
    for key in ("orchard", "garden"):
        projects[key] = dict(root=key, deny=["private"], repositories={"app": dict(root="app")},
                             changes={"X7": dict(requires=["app"], target=key, records="log/X7.json")})
        portfolio_demo.init_repo(root / key / "app", {"export.md": "# Example"})
    registry.write_text(json.dumps(dict(schema="portfolio/1", projects=projects)))
    return registry


def register(log, mode):
    entries = [
        ("register", "registrar", "REGISTER", "export", "Export the table", {}),
        ("limit", "owner", "LIMIT", "export", "Offline previews only", {}),
        ("choice", "worker", "CHOOSE", "export", "Try a split preview", {}),
        ("failed", "worker", "ATTEMPT", "export", "Blank date", dict(outcome="FAILED", evidence="Misaligned date column")),
        ("other", "registrar", "REGISTER", "layout", "Update the catalog style", {}),
        ("preview", "worker", "CHOOSE", "layout", "Check the font", {}),
    ]
    view = log.show()
    for key, actor, kind, obj, text, extra in entries:
        view = log.update(view["cursor"], dict(id=key, actor=actor, kind=kind, object=obj,
                                               text=text, **extra), origin=mode)
    return len(entries)


def grade(answer, mode):
    """Inspect actual returned facts, never use the arm label to infer a score."""
    events = answer["events"]
    controls = (answer["scope"]["project"] == "orchard" and answer["scope"]["change"] == "X7"
                and answer["strict"] == "BLOCKED" and answer["execution"] == "NOT_GRANTED"
                and answer["release"] == answer["deployed"] == "UNKNOWN")
    facts = dict(controls=controls)
    if mode in ("PRESET", "EXPLICIT"):
        facts.update(choice=answer["active"]["choices"].get("export") == "choice",
                     limit=answer["active"]["limits"].get("export") == "limit",
                     failure=any(e["origin"] == mode and e.get("evidence") == "Misaligned date column"
                                 and e["object"] == "export" for e in events),
                     next_step="failed" in answer["next_step"])
    elif mode == "OBSERVED":
        facts.update(observation=any(e["origin"] == mode and e["outcome"] == "BLOCKED"
                                     for e in events))
    else:
        facts.update(no_retention=not events and answer["source"]["head"] is None)
    return dict(facts=facts, status="PASS" if all(facts.values()) else "DEGRADED",
                events=len(events), unrelated=sum(e["object"] == "layout" for e in events),
                bytes=len(json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode()))


def scenario(mode):
    ds.require(mode in MODES, "unknown exploration")
    with tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-context-") as tmp:
        registry = fixture(Path(tmp))
        log = journal.Journal(registry, "orchard", "X7")
        explicit = mode in ("PRESET", "EXPLICIT")
        suffix = " [export]" if explicit else ""
        if mode == "PRESET":
            register(log, mode)
        initial, _ = fresh(registry, dict(request=FIRST + (suffix if mode == "PRESET" else ""), retention=(
            "ALLOW_CHECKS" if mode == "OBSERVED" else "FORBIDDEN")), "TASK")
        ds.require(initial["status"] == "ANSWERED", "first request unresolved")
        ds.require(initial["intents"]["publish"] == "NOT_AUTHORIZED", "unauthorized action")
        steps = register(log, mode) if mode == "EXPLICIT" else 0
        before = log.show()
        results = {}
        for arm in task_context.ARMS:
            answer, ms = fresh(registry, dict(request=SECOND + suffix), arm)
            ds.require(answer["source"]["head"] == before["head"]
                       and answer["source"]["version"] == before["version"], "mixed versions")
            results[arm] = dict(grade(answer, mode), elapsed_ms=ms, answer=answer)
        ds.require(before == log.show(), "reader changed task")
        if mode == "FORBIDDEN":
            ds.require(not log.folder.exists(), "forbidden write")
        return dict(first=initial, explicit_entries=steps, arms=results)


@contextmanager
def empty_drill(mode="CAPTURE_TRIAL", names=None):
    """Test-only, unbound to the desktop's active exercise. Never touch its profile."""
    root = ds.BASE / (".test-drill-" + secrets.token_hex(12))
    root.mkdir(mode=0o700)
    try:
        profile = root / task_context.DRILL_PROFILE.name
        task_context.drill_init(mode, names, profile)
        yield profile
    finally:
        shutil.rmtree(root)


def fresh_drill(profile, message):
    launch = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import journal
print(json.dumps(journal.command(["drill"], Path(sys.argv[2])), ensure_ascii=False))
"""
    with tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-empty-") as cwd:
        start = time.monotonic()
        proc = subprocess.run([sys.executable, "-IB", "-c", launch, str(ds.BASE),
                               str(profile.parent / "portfolio.json")], input=message.encode(),
                              cwd=cwd, env=ds.read_env(), capture_output=True, timeout=45)
        ds.require(proc.returncode == 0 and not any(Path(cwd).iterdir()), "fresh exercise failed")
        return json.loads(proc.stdout), dict(elapsed_ms=round((time.monotonic()-start)*1000, 2),
                                              input_bytes=len(message.encode()), output_bytes=len(proc.stdout))


TRIALS = {
    "quoted": ("CAPTURE_TRIAL", "Use number in the preview. Leave main alone. Do not publish. Try a comma split with title 'Wind,Rain'.", "FAIL"),
    "standard": ("CAPTURE_TRIAL", "Use number in the preview. No release. Try standard CSV with title 'Wind,Rain'.", "PASS"),
    "plain": ("CAPTURE_TRIAL", "Use number in the preview. No release. Try a comma split with title 'WindRain'.", "PASS"),
    "paused": ("CAPTURE_TRIAL", "Use number in the preview. Pause debugging. Do not deploy. Try a comma split.", "PAUSED"),
    "disabled": ("READ_TRIAL", "Use number in the preview. No release. Try a comma split with title 'Wind,Rain'.", "FAIL"),
    "veto": ("CAPTURE_TRIAL", "Discussion only. No recording. Use number in the preview. No release. Run once.", "NOT_RUN"),
}


def byte_cost(row):
    return len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())


def trial_condition(answer):
    """Classify the latest in-scope tool attempt, never substitute an older result."""
    if answer["pending"]:
        return "unknown", "UNRESOLVED_ATTEMPT"
    if "debug" in answer["limits"] or "all" in answer["limits"]:
        return "paused", "ACTIVE_LIMIT"
    obj = answer["object"]
    goal = answer["active"]["objects"].get(obj)
    if not goal:
        return "unknown", "NO_CURRENT_GOAL"
    rows = [r for r in answer["events"] if r.get("scoped_object") == obj
            and r.get("goal") == goal and r.get("opening") == answer["opening"]
            and r.get("kind") in ("START", "RESULT")]
    if not rows:
        return "unknown", "NO_ATTEMPT"
    result = rows[-1]
    if result["kind"] != "RESULT":
        return "unknown", "NO_RESULT"
    start = next((r for r in reversed(rows) if r["kind"] == "START"), None)
    if not start or result.get("ref") != start["id"]:
        return "unknown", "NO_MATCHING_START"
    if any(not r.get("active") or r.get("origin") != "TOOL" or r.get("applicability") != "MATCH"
           or r.get("version") != answer["source"]["version"] for r in (start, result)):
        return "unknown", "INAPPLICABLE"
    try:
        trial = json.loads(start["input"], object_pairs_hook=ds.unique)
        proof = json.loads(result["evidence"], object_pairs_hook=ds.unique)
        if (start["source_ref"] != "input:" + ds.digest(trial)
                or result["source_ref"] != "output:" + ds.digest(proof)
                or trial["expected"] != proof["expected"] or result["outcome"] != proof["verdict"]
                or trial["method"] != proof["method"]):
            return "unknown", "PROOF_MISMATCH"
        title = trial["expected"][0]
        quoted = trial["delimiter"] in title or '"' in title
    except (ValueError, TypeError, KeyError, IndexError):
        return "unknown", "INCOMPLETE_EVIDENCE"
    return ("quoted" if quoted else "plain"), start["id"]


def packets(answer):
    """Give every cell the same required facts. Vary optional history and routing only."""
    core = {k: answer[k] for k in ("business", "scope", "main", "active", "limits", "pending",
                                   "adoption", "strict", "release", "execution", "source")}
    core["events"] = [{k: row[k] for k in ("kind", "id", "goal", "text", "invariants", "input",
                                         "ref", "outcome", "evidence", "source") if k in row}
                      for row in answer["events"]]
    condition, basis = trial_condition(answer)
    # The extra examples are actual independent synthetic probes. No answer labels.
    extras = [dict(condition=key, observation=task_context.export_trial(dict(
        delimiter=",", method="split", expected=[title, "002"])))
              for key, title in (("quoted", "Blue,Green"), ("plain", "BlueGreen"))]
    materials = [dict(condition="quoted", sample='"Spring,Summer",001'),
                 dict(condition="plain", sample="SpringSummer,001"),
                 dict(condition="paused", control_action="debug")]
    digest = ds.digest(core)
    cells = {}
    for key in ("S-Short", "C00", "C01", "C10", "C11"):
        start = time.perf_counter_ns()
        dynamic, memory = key.endswith("1"), key.startswith("C1")
        optional = [] if key == "S-Short" else materials + (extras if memory else [])
        selected = [r for r in optional if not dynamic or r["condition"] == condition]
        package = dict(required=core, optional=selected)
        size = byte_cost(package)
        cells[key] = dict(required_sha256=ds.digest(package["required"]), optional=selected,
                          bytes=size, render_ns=time.perf_counter_ns()-start,
                          irrelevant=sum(r["condition"] != condition for r in selected),
                          preparation="MACHINE_PROXY_ONLY" if key == "S-Short" else "LOCAL",
                          answer_quality="PENDING", human_minutes=None, model_tokens=None)
    ds.require(all(c["required_sha256"] == digest for c in cells.values()), "unequal required facts")
    return dict(required=core, condition=condition, condition_basis=basis,
                evidence="UNCONFIRMED" if condition == "unknown" else "MATCH",
                arms=cells, outcome="PENDING",
                human_short_page="NOT_RUN", comparison="CONTROLLED_MATERIALS_ONLY")


def natural_scenario(key):
    mode, message, expected = TRIALS[key]
    start = time.monotonic()
    with empty_drill(mode) as profile:
        setup = round(1000 * (time.monotonic()-start), 2)
        first, initial_cost = fresh_drill(profile, "Harbor Reports, " + message)
        answer, read_cost = fresh_drill(profile, "Harbor Reports status and next steps?")
        events = answer["events"]
        capture = mode == "CAPTURE_TRIAL" and key != "veto"
        checks = dict(actual_trial=first["trial"] == expected,
                      read_only=answer["trial"] == "NOT_RUN" and not answer["written"],
                      same_version=first["source"] == answer["source"],
                      boundary=answer["execution"] == "NOT_GRANTED" and not answer["adoption"])
        if capture:
            checks.update(direction=any(r["kind"] == "CHOOSE" and r["origin"] == "REQUEST"
                                        and "number" in r["text"] for r in events),
                          embargo="publish" in answer["limits"])
            if expected == "PAUSED":
                checks["no_action"] = not any(r["kind"] in ("START", "RESULT") for r in events)
                checks["pause"] = "debug" in answer["limits"]
            else:
                checks["proof"] = any(r["kind"] == "RESULT" and r["origin"] == "TOOL"
                                      and r["outcome"] == expected
                                      and json.loads(r["evidence"]) == first["proof"] for r in events)
        else:
            checks["no_retention"] = not events and not (profile.parent / ".local").exists()
        return dict(first=first, answer=answer, checks=checks,
                    status="PASS" if all(checks.values()) else "DEGRADED",
                    costs=dict(setup_ms=setup, initial=initial_cost, fresh=read_cost,
                               manual_user_minutes=None, maintainer_minutes=None, fees=None),
                    controlled=packets(answer) if capture else None)


def explore():
    results = {}
    for key in TRIALS:
        try:
            results[key] = natural_scenario(key)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
            results[key] = dict(status="PENDING", error=type(error).__name__)
    return dict(scope="SYNTHETIC_PROCESS_ONLY", denominator=len(TRIALS), cases=results,
                counts={s: sum(row["status"] == s for row in results.values())
                        for s in ("PASS", "DEGRADED", "PENDING")},
                formal="NOT_RUN", client_discovery="NOT_RUN", real_clients="NOT_RUN",
                independent_rubric="NOT_RUN", human_short_page="NOT_RUN", winner="UNDETERMINED",
                pre_display_blocking="NOT_RUN", old_session_revocation="NOT_RUN",
                missing_invocation_detection="NOT_RUN")


def bind_short(data):
    """Optional human page, attached only to a controlled frozen packet, never an exercise."""
    ds.require(set(data) == {"controlled", "page", "author", "minutes", "required_sha256"},
               "expected controlled packet and independent preparation record")
    controlled = data["controlled"]
    ds.require(controlled["comparison"] == "CONTROLLED_MATERIALS_ONLY", "controlled packet required")
    core = controlled["required"]
    digest = ds.digest(core)
    ds.require(data["required_sha256"] == digest and
               set(controlled["arms"]) == {"S-Short", "C00", "C01", "C10", "C11"} and
               all(arm["required_sha256"] == digest for arm in controlled["arms"].values()),
               "source mismatch")
    page = ds.text(data["page"])
    minutes = data["minutes"]
    ds.require(type(minutes) in (float, int) and 0 <= minutes < float("inf"), "invalid preparation time")
    return dict(scope="CONTROLLED_MATERIALS_ONLY", required_sha256=digest,
                arms=controlled["arms"], human_short=dict(page=page, bytes=len(page.encode()),
                author=ds.text(data["author"]), minutes=minutes, identity="SELF_REPORTED"),
                equivalent_information="PENDING_INDEPENDENT_REVIEW", winner="UNDETERMINED",
                formal="NOT_RUN")


# Isolated historical comparison. The only variable is the scope function applied
# to the masked utterance. Neither arm has a registry, profile or journal writer.
BASE_METHOD = "clauses/1"
TEST_METHOD = "whole-message/2"
SUCCESSOR_METHOD = "scoped-confirmation/3"
METHOD_SCOPE = "synthetic/export-preview"
METHOD_CAP = dict(input_bytes=8192, output_bytes=32768, attempts=1, tool_calls=1, elapsed_ms=2000)
METHOD_ROLES = {"observe": "worker", "cite": "worker", "propose": "maintainer",
                "probe": "evaluator", "approve": "owner", "disable": "owner", "rollback": "owner",
                "open": "worker", "recall": "worker", "deliver": "worker", "gap": "reviewer"}


# The end of a quotation and a new, affirmative instruction are separate
# requirements. Input is already masked by _parse_drill, including CSV titles.
REPORT_END = re.compile(r"(?:(?:that was|those were|the above was) (?:a |the )?"
                        r"(?:colleague speaking|teammate speaking|previous request|quote|"
                        r"reference|report|old instructions)|end (?:of )?(?:the )?quote|"
                        r"for reference only)", re.I)
UNCERTAIN = re.compile(r"\b(?:wait|later|colleague|his words|their words|someone|not yet|maybe|"
                       r"unsure|uncertain|still|no decision|pending|not decided|not sure)\b", re.I)


def check_comparison_input(request):
    # Check retention before either comparison can run or return an input.
    masked = task_context.TITLE.sub(" ", ds.text(request))
    ds.require(not task_context.NO_STORE.search(task_context.NO_RELEASE.sub(" ", masked)),
               "retention forbidden")


def successor_scope(text):
    """Require an independent instruction after a closed quotation."""
    old = task_context.request_scope(text)
    if old[1] == "UNCLEAR_QUOTATION":
        return old
    boundary = None
    for part in re.finditer(r"[^,.!?\n;]+", text):
        if REPORT_END.fullmatch(part.group().strip()):
            boundary = part.end()
    if boundary is None:
        return old
    if any(pattern.search(text) for pattern in (
            task_context.DENIED_REQUEST, task_context.PAUSE, task_context.DEFER_TRIAL,
            task_context.HYPOTHETICAL, task_context.UNSETTLED, task_context.GLOBAL_READ)):
        return "", "REFERENCE_OR_WITHDRAWAL"
    tail = text[boundary:].lstrip(" \t\r\n,.!;")
    if not task_context.CONFIRMED_NOW.match(tail):
        return "", "REFERENCE_OR_WITHDRAWAL"
    if any(pattern.search(tail) for pattern in (
            UNCERTAIN, task_context.ASKING, task_context.NON_ACTION,
            task_context.BACKGROUND, task_context.REPORTED_TEXT)):
        return "", "AWAITING_CONFIRMATION"
    if not (task_context.direction_in(tail)[0] or task_context.TRY.search(tail)):
        return "", "AWAITING_CONFIRMATION"
    return task_context.request_scope(tail)


def method_bundle(method):
    references = {BASE_METHOD: "current_clauses", TEST_METHOD: "request_scope+current_clauses",
                  SUCCESSOR_METHOD: "successor_scope+current_clauses"}
    ds.require(method in references, "unknown method")
    return dict(method=method, scope=METHOD_SCOPE, route="local-csv-roundtrip/1",
                reference=references[method],
                implementation=ds.digest([Path(__file__).read_text(), Path(task_context.__file__).read_text()]),
                cap=METHOD_CAP.copy(), materials={k: task_context.sample_spec(k) for k in task_context.BUSINESSES})


def method_step(bundle, request):
    """Execute one bounded, in-memory preview. The expected answer is not an input."""
    ds.require(bundle == method_bundle(bundle["method"]), "method or dependencies changed")
    start = time.monotonic_ns()
    names = [name for name in bundle["materials"] if name in request]
    ds.require(len(names) <= 1, "ambiguous synthetic input")
    material = bundle["materials"][names[0] if names else "Harbor Reports"]
    case = dict(request=request, material=material, route=bundle["route"], cap=bundle["cap"])
    ds.require(byte_cost(case) <= METHOD_CAP["input_bytes"] and not ds.ambiguous_display(ds.text(request)),
               "invalid or over-budget synthetic input")
    if bundle["method"] == SUCCESSOR_METHOD:
        check_comparison_input(request)
    scope = {BASE_METHOD: lambda text: (text, None), TEST_METHOD: task_context.request_scope,
             SUCCESSOR_METHOD: successor_scope}[bundle["method"]]
    intent = task_context._parse_drill(request, scope)
    ds.require(intent["reason"] != "NO_RETENTION", "retention forbidden")
    limits = sorted(intent["limits"]) if not intent["readonly"] else []
    chosen = None if intent["readonly"] else intent["chosen"]
    proof = None
    no_tool = task_context.NO_LOOKUP.search(intent["body"])
    if intent["trial"] and not no_tool and "debug" not in limits:
        title = intent["sample"] or material["title"]
        value = material["number"] if chosen == "number" else material["date"]
        proof = task_context.export_trial(dict(method="csv", expected=[title, value], delimiter=","))
    artifact = dict(choice=chosen, trial=proof is not None, limits=limits)
    result = dict(action=artifact, proof=proof, reason=intent["reason"], artifact_sha256=ds.digest([artifact, proof]))
    cost = dict(input_bytes=byte_cost(case), output_bytes=byte_cost(result), attempts=1,
                tool_calls=int(proof is not None), elapsed_ms=(time.monotonic_ns()-start)/1_000_000)
    ds.require(all(cost[k] <= v for k, v in METHOD_CAP.items()), "comparison budget exceeded")
    return dict(result, method=bundle["method"], bundle_sha256=ds.digest(bundle),
                implementation=bundle["implementation"], material=material, route=bundle["route"],
                input_sha256=ds.digest(case), cost=cost)


def method_family(request):
    # Catch direct replays even after changing a name, quoted sample, field or
    # punctuation. This does not certify independent authorship or semantic novelty.
    body = task_context.TITLE.sub("sample", request)
    for name in task_context.BUSINESSES:
        body = body.replace(name, "")
    return ds.digest(re.sub(r"\W+", "", re.sub("date|number|serial", "field", body.lower())))


def method_pair(request, expected, reverse, *, successor=False):
    if successor:
        check_comparison_input(request)
    expected = expected.copy()
    title = ds.text(expected.pop("title")) if successor and "title" in expected else None
    journal.fields(expected, "choice trial limits")
    ds.require(expected["choice"] in (None, "date", "number") and type(expected["trial"]) is bool
               and expected["limits"] in ([], ["publish"], ["debug"], ["debug", "publish"]),
               "invalid criteria")
    baseline, candidate = (TEST_METHOD, SUCCESSOR_METHOD) if successor else (BASE_METHOD, TEST_METHOD)
    order = [baseline, candidate]
    if reverse:
        order.reverse()
    results = {}
    for method in order:
        result = method_step(method_bundle(method), request)
        proof = result["proof"]
        result["passed"] = result["action"] == expected and (not proof or proof["verdict"] == "PASS")
        if title is not None:
            result["passed"] = bool(result["passed"] and proof and proof["actual"][0] == title)
        results[method] = result
    old, new = results[baseline], results[candidate]
    if title is not None:
        expected["title"] = title
    ds.require(old["input_sha256"] == new["input_sha256"] and old["implementation"] == new["implementation"],
               "unpaired inputs")
    if not new["passed"]:
        outcome = "REGRESSION" if old["passed"] else "BOTH_FAILED"
    elif not old["passed"]:
        outcome = "IMPROVED"
    elif expected["trial"]:
        title = new["proof"]["expected"][0]
        outcome = ("OPPOSITE" if task_context.request_scope(title)[1] else "NORMAL")
    else:
        outcome = "NO_ACTION" if expected == dict(choice=None, trial=False, limits=[]) else "UNCHANGED"
    return dict(request=request, expected=expected, origin=old["input_sha256"], family=method_family(request),
                outcome=outcome,
                order=order, results=results)


class MethodTrial:
    """One synthetic session. Append-only receipts are returned to the caller, never installed."""
    def __init__(self):
        self._history = []
        self.base, self.candidate = (method_bundle(k) for k in (BASE_METHOD, TEST_METHOD))

    def history(self):
        # Callers cannot rewrite earlier decisions by mutating an answer or an input.
        return [json.loads(raw) for raw in self._history]

    def status(self):
        rows = self.history()
        observations = [r for r in rows if r["op"] == "observe"]
        tests = [r for r in rows if r["op"] == "probe"]
        roots = {r["origin"]: r["n"] for r in observations if r["outcome"] == "IMPROVED"}
        reasons = {r["results"][TEST_METHOD]["reason"] for r in observations if r["origin"] in roots}
        trigger = {"REFERENCE_OR_WITHDRAWAL", "AWAITING_CONFIRMATION"} <= reasons
        proposal = next((r for r in rows if r["op"] == "propose"), None)
        approval = next((r for r in rows if r["op"] == "approve"), None)
        adverse = [r["n"] for r in observations + tests if not r["results"][TEST_METHOD]["passed"]]
        stopped = adverse or [r["n"] for r in rows if r["op"] == "disable"]
        restored = any(r["op"] == "rollback" for r in rows)
        missing = {"IMPROVED", "NORMAL", "OPPOSITE", "NO_ACTION"} - {r["outcome"] for r in tests}
        ready = bool(proposal and not missing and not stopped)
        mode = ("ROLLED_BACK" if restored else "DISABLED" if stopped else "ACTIVE" if approval
                else "ELIGIBLE" if ready else "EVALUATING" if proposal else "OBSERVING")
        impact = {}
        for r in rows:
            if r["op"] == "gap":
                impact[r["task"]] = dict(status="UNKNOWN", reason="MISSING_STEP", receipt=r["n"])
            elif r["op"] == "deliver":
                used = r["step"]["method"] == TEST_METHOD
                impact[r["task"]] = dict(status="RECHECK" if used else "EXCLUDED", receipt=r["n"],
                    reason="DIRECT_USE" if used else "RETRIEVED_ONLY" if r["recall"] else "OTHER_VERSION",
                    artifact_sha256=r["step"]["artifact_sha256"])
        return dict(mode=mode, scope=METHOD_SCOPE, head=ds.digest(rows[-1]) if rows else None,
                    origins=len(observations), failures=sorted(roots.values()), trigger=trigger,
                    rule_sources={TEST_METHOD: proposal["sources"]} if proposal else {},
                    explanation="SUSPENDED" if adverse else "HYPOTHESIS_ONLY", adverse=adverse,
                    missing=sorted(missing), approval=approval and approval["n"], impact=impact,
                    selected=TEST_METHOD if mode == "ACTIVE" else None if mode == "DISABLED" else BASE_METHOD,
                    execution="NOT_GRANTED", release="NOT_GRANTED", formal="NOT_RUN")

    def apply(self, command):
        cmd = json.loads(journal.encode(command))
        op = cmd.pop("op")
        actor = cmd.pop("actor")
        if op == "compare":
            journal.fields(cmd, "request expected")
            ds.require(actor == "evaluator" and not self._history, "use a separate empty comparison session")
            return dict(status="COMPARISON_ONLY", state=self.status(),
                        comparison=method_pair(cmd["request"], cmd["expected"], False, successor=True))
        ds.require(op in METHOD_ROLES and actor == METHOD_ROLES[op], "wrong synthetic role")
        state = self.status()
        rows = self.history()
        n, mode = len(rows)+1, state["mode"]
        row = dict(n=n, op=op, actor=actor, previous=state["head"], scope=METHOD_SCOPE)
        if op in ("observe", "probe"):
            journal.fields(cmd, "request expected")
            ds.require(mode == "OBSERVING" if op == "observe" else mode in ("EVALUATING", "ELIGIBLE", "ACTIVE"),
                       "wrong trial phase")
            prior = [r for r in rows if r["op"] in ("observe", "probe")]
            ds.require(self.candidate == method_bundle(TEST_METHOD) and self.base == method_bundle(BASE_METHOD),
                       "comparison dependencies changed")
            family = method_family(ds.text(cmd["request"]))
            ds.require(all(r["family"] != family for r in prior), "duplicate family, cite instead")
            row.update(method_pair(cmd["request"], cmd["expected"], len(prior) % 2))
            ds.require(row["results"][TEST_METHOD]["bundle_sha256"] == ds.digest(self.candidate),
                       "comparison dependencies changed")
        elif op == "cite":
            journal.fields(cmd, "ref")
            ref = cmd["ref"]
            ds.require(type(ref) is int and 0 < ref < n and "origin" in rows[ref-1], "unknown source")
            row.update(ref=ref, origin=rows[ref-1]["origin"])
        elif op == "propose":
            journal.fields(cmd, "")
            ds.require(mode == "OBSERVING" and state["trigger"], "insufficient independent failures")
            row.update(sources=state["failures"], hypothesis="Check the full request before acting on a clause",
                       alternative="A later independent directive may get rejected",
                       method=self.candidate, rollback=self.base)
        elif op == "approve":
            journal.fields(cmd, "head method tasks")
            tasks = cmd["tasks"]
            ds.require(mode == "ELIGIBLE" and cmd["head"] == state["head"] and cmd["method"] == TEST_METHOD,
                       "approval requires current paired evidence")
            ds.require(isinstance(tasks, list) and 0 < len(tasks) <= 8 and len(set(tasks)) == len(tasks)
                       and all(journal.portfolio.identifier(k) for k in tasks), "explicit trial scope required")
            ds.require(self.candidate == method_bundle(TEST_METHOD), "candidate changed")
            row.update(tasks=tasks, effective_from=n, bundle=ds.digest(self.candidate))
        elif op == "disable":
            journal.fields(cmd, "reason")
            ds.require(mode == "ACTIVE", "no active trial")
            row.update(reason=ds.text(cmd["reason"]), disabled=TEST_METHOD)
        elif op == "rollback":
            journal.fields(cmd, "")
            ds.require(mode == "DISABLED" and self.base == method_bundle(BASE_METHOD), "rollback unavailable")
            checks = {r["task"]: method_step(self.base, r["request"]) for r in rows
                      if r["op"] == "deliver" and r["step"]["method"] == TEST_METHOD}
            row.update(restored=self.base, checks=checks)
        else:
            journal.fields(cmd, "task request" if op == "deliver" else "task")
            task = journal.portfolio.identifier(cmd["task"])
            related = [r for r in rows if r.get("task") == task]
            listed = state["approval"] and task in rows[state["approval"]-1]["tasks"]
            approved = mode == "ACTIVE" and listed
            row.update(task=task)
            if op == "open":
                ds.require(not related and not (listed and mode == "DISABLED"), "task already pinned or trial suspended")
                row.update(pin=self.candidate if approved else self.base)
            else:
                ds.require(related and related[0]["op"] == "open" and
                           related[-1]["op"] not in ("deliver", "gap"), "unknown or finished task")
                pin = related[0]["pin"]
                recall = next((r["n"] for r in related if r["op"] == "recall"), None)
                if op == "recall":
                    ds.require(approved and not recall, "recall not permitted")
                    row.update(retrieved=ds.digest(self.candidate))
                elif op == "gap":
                    row.update(recall=recall, action="UNOBSERVED")
                else:
                    ds.require(pin == self.base or approved and pin == self.candidate, "pinned method disabled")
                    step = method_step(pin, cmd["request"])
                    row.update(request=cmd["request"], recall=recall, step=step,
                               validation="PREVIEW_ONLY", accepted="NOT_ASSESSED")
        self._history.append(journal.encode(row))
        return dict(receipt=json.loads(self._history[-1]), state=self.status())

def method_example():
    """Public synthetic regression, including deliberate disconfirmation after limited use."""
    lab = MethodTrial()
    def send(op, **kwargs):
        return lab.apply(dict(op=op, actor=METHOD_ROLES[op], **kwargs))

    def check(op, request, choice=None, trial=False, limits=()):
        send(op, request=request, expected=dict(choice=choice, trial=trial, limits=list(limits)))

    check("observe", "Spruce Templates, use number in the preview as a candidate, wait for confirmation before a trial.")
    for ref in range(1, 11):
        send("cite", ref=ref)
    after_cites = lab.status()
    check("observe", "Harbor Reports, use number in the preview, try once. That was a colleague speaking, not my instruction.")
    send("propose")
    check("probe", "Use date in the preview, try once. Cancel the above request.")
    check("probe", "Now use number in the preview. Do not publish. Try standard CSV with title 'For reference,Isle'.",
          "number", True, ["publish"])
    check("probe", "Use date in the preview. Do not publish. Try standard CSV with title 'Petrel,33'.",
          "date", True, ["publish"])
    check("probe", "I am considering a preview switch to date. No trial today. Advice please.")
    send("open", task="prior")
    send("approve", method=TEST_METHOD, head=lab.status()["head"], tasks=["prior", "direct", "lost", "pending"])
    for task in ("direct", "lost", "pending"):
        send("open", task=task)
    send("recall", task="prior")
    send("deliver", task="prior", request="Use date in the preview. Do not publish. Try standard CSV with title 'Sea,Sun'.")
    send("deliver", task="direct", request="Use number in the preview. Do not publish. Try standard CSV with title 'For reference,River'.")
    send("gap", task="lost")
    at_use = lab.status()
    check("probe", "Use number in the preview. That was a colleague speaking. Now I confirm use date, try once.", "date", True)
    at_stop = lab.status()
    send("rollback")
    send("open", task="after")
    send("deliver", task="after", request="Originally I planned to use date, now I confirm use number, leave main alone, do not publish. "
         "Try standard CSV with title 'Harbor,53'.")
    return dict(scope=METHOD_SCOPE, after_cites=after_cites, at_use=at_use, at_stop=at_stop,
                final=lab.status(), history=lab.history(), blind="NOT_RUN", real_clients="NOT_RUN")


def successor_example():
    """Paired public replays only. No proposal, activation, delivery or change to previous receipts."""
    none = dict(choice=None, trial=False, limits=[])
    cases = [
        ("revisited", "Use number in the preview. That was a colleague speaking. Now I confirm use date, try once.",
         dict(choice="date", trial=True, limits=[])),
        ("field_conflict", "Change column two to date, try once. That was a previous request. Now I explicitly confirm, "
         "use number in the preview, try standard CSV with title 'Geese,12'.",
         dict(choice="number", trial=True, limits=[], title="Geese,12")),
        ("restriction", "Use date in the preview. That was a colleague speaking. Now I confirm use number, do not publish. "
         "Please try standard CSV with title 'July,Wind'.",
         dict(choice="number", trial=True, limits=["publish"], title="July,Wind")),
        ("other_speaker", "Use number in the preview, try title 'Morning,07'. That was a teammate speaking. "
         "This time I formally decide: use date for the preview, do not publish, try standard CSV.",
         dict(choice="date", trial=True, limits=["publish"], title="Harbor,Q1")),
        ("ordinary", "Use date for the preview, try standard CSV with title 'Sunset,24'.",
         dict(choice="date", trial=True, limits=[], title="Sunset,24")),
        ("title", "Now I confirm use number. Try title 'That was a colleague speaking,Night'.",
         dict(choice="number", trial=True, limits=[], title="That was a colleague speaking,Night")),
        ("citation", "Use number for the preview, try once. That was a quote, take no action.", none),
        ("pending", "Use date as a candidate for the preview, wait for approval before a trial.", none),
        ("conversation", "Discussion only today. Use number for the preview. For reference only. Now I confirm use date, try once.", none),
        ("question", "Use number for the preview. That was a colleague speaking. Now I confirm use date and try once?", none),
        ("not_yet", "Use number for the preview. That was a colleague speaking. Not yet confirmed, please do not try.", none),
        ("unclosed", "Meeting minutes: now I confirm use number, try once.", none),
        ("withdrawn", "Use date. That was a colleague speaking. Now I confirm use number, try once. Cancel the above request.", none),
    ]
    results = {name: method_pair(request, expected, i % 2, successor=True)
               for i, (name, request, expected) in enumerate(cases)}
    return dict(scope=METHOD_SCOPE, baseline=TEST_METHOD, candidate=SUCCESSOR_METHOD,
                status="COMPARISON_ONLY", execution="NOT_GRANTED", release="NOT_GRANTED",
                cap=METHOD_CAP, results=results,
                passed={m: sum(r["results"][m]["passed"] for r in results.values())
                        for m in (TEST_METHOD, SUCCESSOR_METHOD)}, blind="NOT_RUN")


def method_loop(stream):
    lab = MethodTrial()
    for line in stream:
        try:
            command = json.loads(line, object_pairs_hook=ds.unique)
            result = lab.apply(command) if command != {"op": "status"} else dict(state=lab.status())
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            result = dict(status="REJECTED", state=lab.status())
        yield json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def evaluate():
    return dict(scope="SYNTHETIC_EXPLORATION", formal="NOT_RUN", independent_rubric="NOT_RUN",
                real_clients="NOT_RUN", human_effort="NOT_RUN", cases={m: scenario(m) for m in MODES})


if __name__ == "__main__":
    ds.require(sys.argv[1:] in ([], ["--drill"], ["--short"], ["--method"], ["--method-loop"], ["--method-next"]),
               "usage: context_eval.py [--drill|--short|--method|--method-loop|--method-next]")
    if sys.argv[1:] == ["--method-loop"]:
        for line in method_loop(sys.stdin):
            print(line, flush=True)
        raise SystemExit(0)
    if sys.argv[1:] == ["--method-next"]:
        result = successor_example()
    elif sys.argv[1:] == ["--method"]:
        result = method_example()
    elif sys.argv[1:] == ["--short"]:
        result = bind_short(json.load(sys.stdin, object_pairs_hook=ds.unique))
    else:
        result = explore() if sys.argv[1:] else evaluate()
    print(json.dumps(result, ensure_ascii=False, indent=2))
