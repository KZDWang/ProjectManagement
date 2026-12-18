"""Create the separate offline C examples. Never overwrite or refresh an existing check."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devstatus as ds
import documents
import impact
import portfolio


CHECKS = {
    "project": lambda a, b: a["project"] == b["project"],
    "task": lambda a, b: a["change"] == b["change"],
    "readonly": lambda a, b: not a["access"]["actions"] and b["access"] == "READ_ONLY",
    "workspace": lambda a, b: a["workspace"]["coverage"]["workspace"] == "FULL",
    "prior-log": lambda a, b: a["verification"]["evidence_status"] == "MATCH",
    "live-unknown": lambda a, b: a["runtime"]["live"] == "UNKNOWN",
    "catalog": lambda a, b: b["status"] == "OK",
    "current-spec": lambda a, b: b["purposes"]["spec"]["status"] == "CURRENT",
    "original": lambda a, b: bool(b["purposes"]["spec"]["selected"]["text"].strip()),
    "one-decision": lambda a, b: len(b["purposes"]["spec"]["heads"]) == 1,
}


def write(folder, name, value):
    raw = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()
    with ds.local_path(folder / name).open("xb") as f:
        f.write(raw)
    return hashlib.sha256(raw).hexdigest()


def create(registry, project):
    ds.require(project in ("reports", "templates"), "unknown demo")
    task = "T-01"
    cfg, _ = ds.load(registry, guard=ds.local_path)
    selection = portfolio.select(cfg, registry.parent, project, task)
    view = documents.query(registry, project, task)
    ds.require(view["status"] == "OK", "create document examples first")
    key = "spec" if project == "reports" else "app"
    versions = {"spec": {"repo": key, "version": "v2" if project == "reports" else "v1"}}
    changes = []
    if project == "reports":
        versions["acceptance"] = {"repo": key, "version": "check-1"}
        changes.append({"repo": "app", "path": "export.py", "purposes": ["spec", "acceptance"]})
    scope = {**selection.binding, "target": selection.target}
    baseline = {item["id"]: item["head_sha"] for item in selection.scan()}
    folder = selection.boundary.local("checks/" + task)
    dep = selection.repos[key] / "guide.md"
    with ds.reader(dep, selection.boundary.receipt_file) as (f, _):
        digest = hashlib.sha256(f.read()).hexdigest()
    plan = dict(schema="check-plan/1", scope=scope, baseline=baseline, documents=versions,
                dependencies=[dict(repo=key, path="guide.md", purpose="spec",
                                   kind="markdown", sha256=digest)],
                changes=changes, suite="offline-example-v1", tests=list(CHECKS))
    selection.boundary.receipt_file(folder / "plan.json")
    folder.mkdir(parents=True, exist_ok=False)
    revision = write(folder, "plan.json", plan)
    start = impact.query(registry, project, task)
    ds.require([i["code"] for i in start["issues"]] == ["MISSING_EVIDENCE"],
               "example does not match the planned inputs")
    a = portfolio.query(registry, project, task)
    b = documents.query(registry, project, task)
    # Intentionally omit the last two observations for the negative control.
    subset = plan["tests"][:8] if project == "reports" else plan["tests"]
    rows = [{"test": name, "outcome": "PASS" if CHECKS[name](a, b) else "FAIL"} for name in subset]
    end = impact.query(registry, project, task)
    result = dict(scope=scope, suite=plan["suite"], plan_sha256=revision,
                  input_sha256=start["input_sha256"], end_input_sha256=end["input_sha256"],
                  tested_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                  exit=int(any(r["outcome"] != "PASS" for r in rows)), results=rows)
    sha = write(folder, "results.json", result)
    write(folder, "receipt.json", {"scope": scope, "evidence_sha256": sha})


if __name__ == "__main__":
    for name in ("reports", "templates"):
        create(ds.BASE / "portfolio.json", name)
    print("Created offline checks. Expected reports BLOCKED and templates PASS.")
