"""Rebuild a task handoff from the selected originals, without a display cache."""
import json
from pathlib import Path
import subprocess
import sys

import devstatus as ds
from devstatus import require
import documents
import impact
import portfolio

SCHEMA = "devstatus-handoff/1"


def collect(selected):
    """Join independently checked observations, retaining their separate authority."""
    status = selected.read()
    docs = documents.inspect(selected)
    strict = impact.inspect(selected)
    root = selected.boundary.root
    scope = {**selected.binding, "target": selected.target}
    status["source"]["path"] = str(selected.record.relative_to(root))
    workspace = status["workspace"]
    for repo in workspace["repositories"]:
        repo["root"] = str(Path(repo["root"]).relative_to(root))
    if "repositories" in strict:
        for repo in workspace["repositories"]:
            other = strict["repositories"][repo["id"]]
            require((repo["head_sha"], repo["worktree_digest"]) == (other["head"], other["digest"]),
                    "repository changed between checks")
        require(status["decision"] == strict["decision"] and
                status["verification"] == strict["prior_verification"], "record changed between checks")
        require(ds.digest({k: v for k, v in docs.items() if k != "directory"}) ==
                strict["document_sha256"], "document versions changed between checks")

    reader = documents.Originals(selected)
    events, adopted, trials = [], {}, []
    issues = list(strict["issues"])
    if docs["status"] == "MISSING":
        issues.append({"code": "MISSING_CATALOG"})
    for purpose, row in docs["purposes"].items():
        events.extend(row["decisions"])
        current = row["current"]
        version = next((v for v in row["revisions"] if v["version"] == current), None)
        adopted[purpose] = dict(status=row["status"], version=current, heads=row["heads"],
                                document=version and version["document"],
                                original=version and version["source"], issues=row["issues"])
        if not current:
            issues.append(dict(code="NO_CONFIRMED_VERSION", purpose=purpose))
        if "document_sha256" not in strict:
            issues.extend(dict(code="DOCUMENT_GAP", purpose=purpose, gap=i) for i in row["issues"])
    for trial in docs["trials"]:
        item = dict(trial)
        if trial["state"] == "RECOVERABLE":
            grant, state = reader.proof(trial["retention"])
            subject = {k: v for k, v in trial.items()
                       if k not in ("retention", "state", "approval", "deployment")}
            require(state == "MATCH" and grant["trial_sha256"] == ds.digest(subject),
                    "retention changed during handoff")
            item["retained_at"] = grant["at"]
            item["retained_by"] = grant["by"]
        else:
            issues.append(dict(code="TRIAL_UNAVAILABLE", trial=trial["id"], state=trial["state"]))
        trials.append(item)
    events.sort(key=lambda e: (documents.moment(e["at"]), e["id"]))
    verification = status["verification"]
    if verification["verdict"] != "PASS" or verification["applicability"] != "MATCH":
        issues.append(dict(code="PRIOR_VERIFICATION", verdict=verification["verdict"],
                           applicability=verification["applicability"]))
    runtime = status["runtime"]
    if runtime["last_observation"] is not None:
        obs = runtime["last_observation"]
        if obs["applicability"] != "MATCH":
            issues.append(dict(code="OBSERVATION_UNCONFIRMED", applicability=obs["applicability"]))
    decision = status["decision"]
    if decision["state"] == "PAUSED":
        next_step = "Stay paused. Check the pause decision and authorization to resume."
    elif verification["verdict"] == "FAIL":
        next_step = "Review the previous failure and its scope. Check the test plan and results for this version."
    elif any(i["code"] == "MISSING_PLAN" for i in issues):
        next_step = "Check the test plan and source documents."
    elif issues:
        next_step = "Review each gap and rerun the checks on the same version."
    else:
        next_step = "Read the adopted sources. Verify live state and release permission separately."
    return dict(schema=SCHEMA, scope=scope, access="READ_ONLY", workspace=workspace,
                records=status["source"], verification=verification, control=decision,
                documents=dict(directory=str(reader.folder.relative_to(root)),
                               status=docs["status"], catalog_sha256=docs["catalog_sha256"]),
                discussions=events, trials=trials, adoption=adopted, runtime=runtime,
                checks=dict(directory="checks/" + scope["change"], report=strict),
                issues=issues, next_step=next_step, release="UNKNOWN",
                clients={"natural_language": "NOT_RUN", "real_clients": "NOT_RUN"})


def query(registry, project, change):
    registry = Path(registry).absolute()
    config, original = ds.load(registry, guard=ds.local_path)
    selected = portfolio.select(config, registry.parent, project, change)
    # Status and the Git-layer check share one inventory per pass. Always
    # re-list Git and reopen guarded paths. Re-read content twice for evidence.
    with ds.collection(selected.input_guard) as batch:
        report = collect(selected)
        check = report.get("checks", {}).get("report", {})
        batch.restart(missing_evidence=check.get("verdict") == "BLOCKED"
                      and check.get("issues") == [{"code": "MISSING_PLAN"}]
                      and report["records"]["sha256"] is None)
        require(collect(selected) == report, "inputs changed during handoff")
    require(ds.load(registry, guard=ds.local_path)[1] == original, "registry changed during handoff")
    # Normalize Git layer pairs at the API boundary so the in-process view and
    # the JSON obtained by a separate client have identical value types.
    result = json.loads(json.dumps(report, allow_nan=False))
    return {**result, "state_sha256": ds.digest(result)}


def summary(report):
    scope, check = report["scope"], report["checks"]["report"]
    control, v = report["control"], report["verification"]
    lines = [f"{scope['project']} · {scope['change']}  Strict check {check['verdict']}  "
             f"Decision {control['state']}", report["next_step"],
             f"Previous verification  {v['verdict']} / {v['applicability']}  {v.get('suite', 'unknown')}  "
             f"{v.get('tested_at', 'unknown time')}  {report['records']['path']}",
             f"Evidence status {v.get('evidence_status', 'unknown')}  Handoff grants no permission to execute or release.",
             "Discussion and decisions"]
    if "id" in control:
        lines.append(f"  {control['id']}  {control['state']}  {control['decided_at']}")
    for event in report["discussions"]:
        previous = f" Supersedes {event['supersedes']}" if event["supersedes"] else ""
        lines.append(f"  [{event['purpose']}] {event['id']} {event['kind']} {event['version']}"
                     f"{previous}  {event['at']}  "
                     f"{event['by']} [{event['quote']}] {event['reason']}  {event['source']['path']}")
    if not report["discussions"]:
        lines.append("  No confirmed document decision")
    lines.append("Trials")
    for trial in report["trials"]:
        lines.append(f"  {trial['id']} {trial['version']}  {trial['stage']} {trial['state']}  "
                     f"{trial.get('retained_at', 'unknown retention time')}  {trial['entry']['path']}")
        lines.append(f"    Tested  {', '.join(trial['tested']) or 'none'}  "
                     f"Untested  {', '.join(trial['untested']) or 'unspecified'}")
    if not report["trials"]:
        lines.append("  Unregistered")
    lines.append("Adopted documents  " + report["documents"]["directory"])
    for purpose, doc in report["adoption"].items():
        path = doc["original"]["path"] if doc["original"] else "unverified source"
        lines.append(f"  {purpose}  {doc['version'] or 'unknown'}  {doc['status']}  {path}")
        if doc["heads"]:
            lines.append("    Adoption " + ", ".join(doc["heads"]))
    if not report["adoption"]:
        lines.append("  unconfirmed")
    for repo in report["workspace"]["repositories"]:
        lines.append(f"Repositories {repo['id']}  {repo['root']}  HEAD {repo['head_sha'] or 'uncommitted'}")
    for change in check.get("changes", []):
        lines.append(f"Change {change['repo']}/{change['path']}  {', '.join(change['layers'])}")
    if "evidence" in check:
        proof = check["evidence"]
        lines.append(f"Check evidence  {proof['suite']}  {proof.get('tested_at', 'unknown time')}  "
                     f"{report['checks']['directory']}  Passing checks {impact.pass_count(proof)}")
    runtime = report["runtime"]
    lines.append(f"Runtime observations  {runtime['target']}  Current {runtime['live']}  Release permission {report['release']}")
    past = runtime["last_observation"]
    if past:
        lines.append(f"  Prior {past['build_sha256']}  {past['observed_at']}  "
                     f"{past['applicability']}  {past['evidence']}")
    for gap in report["issues"]:
        message = " ".join(f"{key}={value}" for key, value in gap.items() if key != "code")
        lines.append(f"Gap  {gap['code']} {message}".rstrip())
    lines.append(f"Handoff digest {report['state_sha256']}  Real clients {report['clients']['real_clients']}")
    return "\n".join(map(ds.display, lines))


def main(registry=None):
    try:
        args = sys.argv[1:]
        require(len(args) == 2 or (len(args) == 3 and args[-1] == "--text"),
                "usage: project-handoff PROJECT CHANGE [--text]")
        report = query(registry or ds.BASE / "portfolio.json", *args[:2])
        print(summary(report) if len(args) == 3 else json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps(dict(schema=SCHEMA, error=str(exc) or type(exc).__name__)))
        return 2
