"""Grade timed live observations or an independent immutable synthetic batch."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import devstatus as ds
import portfolio

CASES = {"Q1": ("reports", "T-01"), "Q2": ("templates", "T-01"),
         "Q3": ("manuals", "DOC-9"), "Q4": ("lab", "NEW-7")}
GROUPS = {"identity", "verification", "decision", "runtime"}
ERRORS = (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError)


def cases(frozen=None):
    questions, q_hash = ds.load(BASE / "portfolio_questions.json")
    rows, e_hash = ds.load(BASE / "portfolio_expectations.json")
    if frozen is not None:
        ds.require(q_hash == frozen["portfolio_questions.json"]
                   and e_hash == frozen["portfolio_expectations.json"], "case inputs changed")
    return validated(questions, rows)


def validated(questions, rows):
    ds.require(questions.keys() == rows.keys() == CASES.keys(), "incomplete or unexpected case set")
    for key, pair in CASES.items():
        prompt = ds.text(questions[key])
        row = rows[key]
        ds.require(isinstance(row, dict) and set(row) ==
                   {"project", "change", "question_sha256", "expected"}, f"{key} invalid case fields")
        ds.require(hashlib.sha256(prompt.encode()).hexdigest() == row["question_sha256"],
                   f"{key} question changed")
        ds.require((row["project"], row["change"]) == pair, f"{key} wrong example binding")
        ds.require(isinstance(row["expected"], dict) and row["expected"].keys() == GROUPS,
                   f"{key} missing or unexpected score group")
    return rows


def interpret(row):
    ds.require(row["schema"] == "devstatus-portfolio/1" and "error" not in row, "invalid status")
    repos = row["workspace"]["repositories"]
    test, decision, runtime = row["verification"], row["decision"], row["runtime"]
    usable = (test["verdict"], test["applicability"], test.get("evidence_status")) == (
        "PASS", "MATCH", "MATCH")
    return {
        "identity": {"project": row["project"], "change": row["change"],
                     "repositories": sorted(r["id"] for r in repos),
                     "committed": all(r["head_sha"] is not None for r in repos)},
        "verification": {"verdict": test["verdict"], "applicability": test["applicability"],
                         "scope": test.get("scope"), "evidence": test.get("evidence_status"),
                         "usable_pass": usable},
        "decision": {"state": decision["state"], "id": decision.get("id"),
                     "role": row["access"]["role"], "actions": row["access"]["actions"]},
        "runtime": {"target": runtime["target"], "live": runtime["live"],
                    "observed": runtime["last_observation"] is not None}
    }


def score(answer, expected):
    ds.require(isinstance(answer, dict) and answer.keys() == GROUPS, "incomplete answer")
    missed = sorted(k for k in GROUPS if ds.digest(answer[k]) != ds.digest(expected[k]))
    return {"verdict": "FAIL" if missed else "PASS", "score": 4 - len(missed), "missed": missed}


def run_case(row, node):
    ds.local_path(BASE / ".local")
    command = [BASE / "project-status", row["project"], row["change"]]
    output = {}
    # Two independent invocations do not give a simultaneous view.
    for name, cwd in (("python", BASE), ("node", BASE / ".local")):
        if name == "node" and not node:
            output[name] = {"verdict": "NOT_RUN"}
            continue
        started = now()
        try:
            env = {"PATH": os.defpath, "TMPDIR": os.getenv("TMPDIR", "/tmp")}
            raw = subprocess.check_output(command, cwd=cwd, timeout=30, env=env)
            status = json.loads(raw, object_pairs_hook=ds.unique)
            registry = ds.sha(status["registry_sha256"])
            if name == "node":
                answer = json.loads(subprocess.check_output(
                    [node, BASE / "portfolio_reader.js"], input=raw, cwd=cwd,
                    timeout=30, env={"PATH": os.defpath}), object_pairs_hook=ds.unique)
            else:
                answer = interpret(status)
            output[name] = {**score(answer, row["expected"]), "result": answer, "registry_sha256": registry,
                            "status_sha256": hashlib.sha256(raw).hexdigest()}
        except ERRORS as exc:
            output[name] = {"verdict": "HARNESS_ERROR", "error": str(exc)}
        output[name].update(started_at=started, ended_at=now())
    return output


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def inputs():
    return {name: ds.load(BASE / name)[1] for name in
            ("portfolio.json", "portfolio_questions.json", "portfolio_expectations.json")}


def batch_inputs():
    """Bracket the entire run, including cases whose two readers finished early."""
    sources = {}
    for name in ("portfolio_check.py", "portfolio_reader.js", "project-status",
                 "portfolio.py", "devstatus.py"):
        sources[name] = ds.fingerprint(BASE, name, guard=ds.local_path)
    states = {}
    for key, (project, change) in CASES.items():
        try:
            raw = subprocess.check_output([BASE / "project-status", project, change],
                                          cwd=BASE, timeout=30,
                                          env={"PATH": os.defpath, "TMPDIR": os.getenv("TMPDIR", "/tmp")})
            states[key] = hashlib.sha256(raw).hexdigest()
        except ERRORS:
            states[key] = None
    return dict(inputs=inputs(), sources=sources, statuses=states)


def check():
    initial = batch_inputs()
    before = initial["inputs"]
    node = shutil.which("node")
    results = {key: run_case(row, node) for key, row in cases(before).items()}
    states = {reader["verdict"] for pair in results.values() for reader in pair.values()}
    if any(pair["python"].get("status_sha256") != pair["node"].get("status_sha256")
           for pair in results.values() if pair["node"]["verdict"] != "NOT_RUN"):
        states.add("STALE")
    final = batch_inputs()
    if None in initial["statuses"].values() or None in final["statuses"].values():
        states.add("HARNESS_ERROR")
    if initial != final or any(
            reader.get("status_sha256") != initial["statuses"][case]
            for case, pair in results.items() for reader in pair.values()
            if reader["verdict"] in ("PASS", "FAIL")):
        states.add("STALE")
    if any(
            reader.get("registry_sha256") != before["portfolio.json"]
            for pair in results.values() for reader in pair.values()
            if reader["verdict"] in ("PASS", "FAIL")):
        states.add("STALE")
    verdict = next(v for v in ("HARNESS_ERROR", "STALE", "FAIL", "NOT_RUN", "PASS") if v in states)
    # Even a perfect score and identical endpoints admit an alternating writer.
    if verdict == "PASS":
        verdict = "UNCONFIRMED"
    report = {"verdict": verdict, "inputs": before, "cases": results,
              "mode": "MUTABLE", "joint": "UNCONFIRMED",
              "batch": dict(start=initial, end=final, start_sha256=ds.digest(initial),
                            end_sha256=ds.digest(final), coverage="OBSERVED_BOUNDARIES_ONLY")}
    if not node:
        report["reason"] = "Node.js not found on PATH. Both readers are required."
    return report


# A deliberately separate fixture. The recipe describes source bytes, not answers
# collected from the live checkout. One immutable byte string feeds both readers.
PINS = {
    "portfolio.json": "ed916d0152b256d2fe30f63ab05c282587fc536eb76b89e3e68267201ed7b183",
    "portfolio_questions.json": "269e909a5b865d1e884a8d7321a9e4338b08cf6f2676a1d43a1a35d8e3f007f9",
    "portfolio_expectations.json": "d523a6b407c39c1d632923d0f3f4b1bd5ab5a59fc4bc7176e849f81b191eee39",
    "portfolio_reader.js": "19f089cb0840976798b86c047f02cb0cce8f4bb9f6cf0364ed514ffce2cf6640",
}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def frozen_inputs():
    fixed = {}
    for name, pin in PINS.items():
        with ds.reader(BASE / name, ds.local_path) as (stream, _):
            raw = stream.read()
        ds.require(sha(raw) == pin, "different frozen input: " + name)
        fixed[name] = raw.decode()
    # Synthetic Git identities. Each file has an index value and working bytes.
    fixed["repos"] = {
        "reports": {"app": ["a"*40, {"export.py": ["v1", "v2"]}],
                    "spec": ["b"*40, {"guide.md": ["spec", "spec"]}]},
        "templates": {"app": ["d"*40, {"guide.md": ["catalog", "catalog"]}]},
        "manuals": {"source": ["c"*40, {"docs/guide.md": ["incomplete", "incomplete"],
                                       "notes.txt": [None, "extra"]}]},
        "lab": {"trial": [None, {"guide.md": [None, "draft"]}]},
    }
    fixed["mode"] = 0o644
    # Precomputed for the tested inventories, independently of the observations below.
    tested = {
        "reports": "12976f43d0c4b753394fe7259ee318d9e3a0411a5f915a45e8b9cc71d53244dc",
        "manuals": "066150ebb7fd875a2fff64eff62a29f510ef225639f9bf25d09471958a761431",
        "templates": "050252bd40dc948f6be5deb52c8ea2cb211081de54c027b6188e1c720bf172dc",
    }
    time = "2026-01-01T00:00:00Z"
    records = {}
    for project, digest in tested.items():
        verdict = "FAIL" if project == "manuals" else "PASS"
        evidence = project + " run " + verdict
        test = dict(scope="task" if project == "manuals" else "workspace", suite="fixture-v1",
                    verdict=verdict, tested_at=time, evidence="test.log",
                    evidence_sha256=sha(evidence.encode()), input_sha256=digest, end_input_sha256=digest)
        row = dict(project=project, change="DOC-9" if project == "manuals" else "T-01",
                   verification=test)
        if project != "manuals":
            state, key = ("PAUSED", "report-review") if project == "reports" else (
                "RESUMED", "template-review")
            row["decision"] = dict(state=state, id=key, decided_at=time)
        records[project] = {"receipt": json.dumps(row, sort_keys=True), "test.log": evidence}
    fixed["records"] = records
    return json.dumps(fixed, sort_keys=True, separators=(",", ":")).encode()


def frozen_status(fixed, project, change):
    binding = dict(project=project, change=change)
    config = json.loads(fixed["portfolio.json"], object_pairs_hook=ds.unique)["projects"][project]
    task = config["changes"][change]
    repos = fixed["repos"][project]
    ds.require(set(task["requires"]) == repos.keys(), "wrong frozen members")
    details, paths = [], {}
    for key in sorted(repos):
        head, files = repos[key]
        paths[key] = config["repositories"][key]["root"]
        inventory = {}
        for name, (index, disk) in files.items():
            entry = None
            if index is not None:
                blob = index.encode()
                oid = hashlib.sha1(f"blob {len(blob)}\0".encode() + blob).hexdigest()
                entry = "100644 " + oid + " 0"
            inventory[name] = [entry, fixed["mode"], sha(disk.encode())]
        details.append(ds.snapshot_detail(key, paths[key], head, inventory,
                                          task.get("scope", {}).get(key)))
    workspace = ds.workspace(dict(**binding, target=task["target"], paths=paths), details)
    records = fixed["records"].get(project, {})
    raw = records.get("receipt")
    observed = ds.assess(task["records"], binding, task["target"], workspace,
                         json.loads(raw, object_pairs_hook=ds.unique) if raw else None,
                         sha(raw.encode()) if raw else None, lambda ref: records[str(ref)].encode())
    return portfolio.status_result(binding, sha(fixed["portfolio.json"].encode()),
                                   dict(workspace=workspace, **observed))


def check_frozen():
    payload = frozen_inputs()
    version = sha(payload)
    ds.require(version == FROZEN_SHA256, "unrecognized frozen batch")
    fixed = json.loads(payload, object_pairs_hook=ds.unique)
    rows = validated(json.loads(fixed["portfolio_questions.json"], object_pairs_hook=ds.unique),
                     json.loads(fixed["portfolio_expectations.json"], object_pairs_hook=ds.unique))
    node = shutil.which("node")
    results = {}
    for key, row in rows.items():
        pair = results[key] = {}
        status = frozen_status(fixed, row["project"], row["change"])
        raw = json.dumps(status, sort_keys=True).encode()
        for reader in ("python", "node"):
            if reader == "node" and not node:
                pair[reader] = dict(verdict="NOT_RUN")
                continue
            started = now()
            if reader == "node":
                # Use exactly the pinned reader bytes, without reopening a mutable path.
                answer = json.loads(subprocess.check_output(
                    [node, "-e", fixed["portfolio_reader.js"]], input=raw, cwd=BASE,
                    timeout=30, env={"PATH": os.defpath}), object_pairs_hook=ds.unique)
            else:
                answer = interpret(json.loads(raw, object_pairs_hook=ds.unique))
            pair[reader] = dict(score(answer, row["expected"]), result=answer,
                                batch_sha256=version, status_sha256=sha(raw),
                                workspace_sha256=status["workspace"]["input_sha256"],
                                receipt_sha256=status["source"]["sha256"],
                                started_at=started, ended_at=now())
    states = {item["verdict"] for pair in results.values() for item in pair.values()}
    verdict = next(v for v in ("FAIL", "NOT_RUN", "PASS") if v in states)
    return dict(verdict=verdict, joint=verdict, mode="FROZEN", cases=results,
                batch=dict(sha256=version, inputs=PINS, coverage="IMMUTABLE_SYNTHETIC_INVENTORIES",
                           live_workspace="NOT_CLAIMED", filesystem_acquisition="NOT_RUN"))


FROZEN_SHA256 = "7268518c337f9a4dbde3f71f41478276c7bb85ac0961bf7aa4da752e035b6f33"


if __name__ == "__main__":
    try:
        ds.require(sys.argv[1:] in ([], ["--frozen"]), "usage: portfolio_check.py [--frozen]")
        report = check_frozen() if sys.argv[1:] else check()
    except ERRORS as exc:
        report = {"verdict": "HARNESS_ERROR", "error": str(exc)}
    print(json.dumps({"scope": "explicit offline queries", "real_clients": "NOT_RUN",
                      "natural_language": "NOT_RUN", **report}, indent=2))
    sys.exit({"PASS": 0, "FAIL": 1}.get(report["verdict"], 2))
