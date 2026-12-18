"""Strict, read-only change and evidence checks for a registered local task."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.parse import unquote

import devstatus as ds
import documents
from documents import fields
import impact_git
import portfolio
from devstatus import require
from portfolio import identifier, relative

SCHEMA = "devstatus-check/1"


def location(selection, item):
    key = identifier(item["repo"])
    require(key in selection.repos, "unknown repository")
    path = relative(item["path"])
    selection.dependency_guard(selection.repos[key] / path)
    return key, str(path)


def issue(code, **detail):
    return dict(code=code, **detail)


def markdown(text, node, issues):
    """Small documented Markdown subset. Never execute, browse or auto-open a link."""
    anchors, links = set(), []
    definitions, references = set(), set()
    purpose, repo, source = node
    origin = dict(purpose=purpose, repo=repo, source=source or "@original")

    def label(raw):
        return " ".join(raw.casefold().split())

    fence = None
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        title = re.match(r"^ {0,3}#{1,6}\s+(.+)$", line)
        if title:
            heading = re.sub(r"\s+#+\s*$", "", title[1])
            heading = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", heading)
            base = re.sub(r"[^\w -]", "", heading.strip().casefold()).replace(" ", "-")
            slug, index = base, 0
            while slug in anchors:
                index += 1
                slug = f"{base}-{index}"
            anchors.add(slug)
        line = re.sub(r"(?<!\x60)(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)", "", line)
        definition = re.match(r"^ {0,3}\[([^\]]+)\]:\s*(.*)$", line)
        if definition:
            key = label(definition[1])
            if key in definitions:
                issues.append(issue("DUPLICATE_DEFINITION", label=key, **origin))
            definitions.add(key)
            targets = [definition[2]]
        else:
            targets = re.findall(r"\]\(([^)]*)\)", line)
            for left, right in re.findall(r"\[([^\]]*)\]\[([^\]]*)\]", line):
                references.add(label(right or left))
        for target in targets:
            target = re.sub(r"""\s+(?:"[^"]*"|'[^']*')$""", "", target.strip())
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            if not target.lower().startswith(("https://", "http://", "mailto:")):
                links.append(target)
    for name in sorted(references - definitions):
        issues.append(issue("MISSING_DEFINITION", label=name, **origin))
    return anchors, links


def check_links(sources, allowed, anchors, issues, audit=None, layer="worktree"):
    for purpose, repo, source, links in sources:
        for link in links:
            ref = dict(purpose=purpose, repo=repo, source=source or "@original", link=link, layer=layer)
            try:
                raw, _, anchor = link.partition("#")
                name = unquote(raw, errors="strict")
                anchor = unquote(anchor, errors="strict").casefold()
                ref["anchor"] = anchor
                require(name or anchor, "empty link")
                require(not re.match(r"^[\w+-]+:", name) and not name.startswith("/")
                        and "\0" not in name and "\\" not in name, "unsupported link")
                path = source
                if name:
                    parts = list(Path(source or ".").parent.parts)
                    for part in Path(name).parts:
                        require(part.casefold() != ".git", "metadata link")
                        if part == "..":
                            require(parts, "outside repository")
                            parts.pop()
                        else:
                            parts.append(part)
                    path = str(relative("/".join(parts)))
            except ValueError:
                issues.append(issue("INVALID_LINK", **ref))
                if audit is not None:
                    audit.append(dict(**ref, status="INVALID_LINK"))
                continue
            target = (purpose, repo, path)
            if purpose == "@file":
                # No affected purpose was claimed. Only require a matching, authorized
                # target in this repository, without assuming all purposes use it.
                candidates = [n for n in allowed if n[1:] == target[1:]]
                if candidates:
                    target = max(candidates, key=lambda n: (n in anchors, anchor in anchors.get(n, ())))
            code = "MATCH"
            if target not in allowed:
                code = "UNDECLARED_REFERENCE"
            elif target not in anchors:
                code = "BROKEN_REFERENCE"
            elif anchor and anchor not in anchors[target]:
                code = "MISSING_ANCHOR"
            if code != "MATCH":
                issues.append(issue(code, path=path, **ref))
            if audit is not None:
                audit.append(dict(**ref, path=path, status=code))


def check_names(selection, plan, visible, index, changes):
    # The same path can serve multiple purposes. Two spellings must never refer to it.
    spellings = {}

    def register(repo, name):
        key = (repo, portfolio.canonical(name))
        require(spellings.setdefault(key, name) == name, "aliased file path: " + name)

    for repo, name in visible | set(index):
        register(repo, name)
    for row in changes:
        register(row["repo"], row["path"])
    for item in plan["dependencies"] + plan["changes"]:
        register(*location(selection, item))


def staged_links(selection, plan, changes, index, allowed, sources, anchors, observed, issues, audit):
    """Validate the index separately, including targets that differ only in the index."""
    staged = {c["repo"] for c in changes if "staged" in c["layers"]}
    if not staged:
        return
    markdown_nodes = {(d["purpose"], d["repo"], d["path"]) for d in plan["dependencies"]
                      if d["kind"] in ("markdown", "capability")}
    removed = {(c["repo"], c["path"]) for c in changes
               if c["layers"].get("staged", {}).get("kind") == "DELETED"}
    external = {(d["purpose"], d["repo"], d["path"]) for d in observed
                if d.get("git_visible") is False}
    stage_anchors, stage_sources, gaps = {}, [], []
    for purpose, key, name, links in sources:
        node = (purpose, key, name)
        if key in staged and (name is None or
                              (node in external and (key, name) not in removed)):
            stage_anchors[node] = anchors[node]
            stage_sources.append((*node, links))
    for node in sorted(n for n in allowed if n[2] is not None and n[1] in staged):
        purpose, key, name = node
        oid = index.get((key, name))
        if oid is None:
            # Only explicitly pinned, Git-ignored inputs are available without an index entry.
            if node in anchors and node in external and (key, name) not in removed:
                stage_anchors[node] = anchors[node]
            continue
        stage_anchors[node] = set()
        if name.casefold().endswith(".md") or node in markdown_nodes:
            selection.dependency_guard(selection.repos[key] / name)
            raw = ds.git(selection.repos[key], "cat-file", "blob", oid)
            try:
                body = raw.decode("utf-8")
                if not ds.visible_text(body):
                    gaps.append(issue("EMPTY_MARKDOWN", repo=key, path=name, purpose=purpose))
                stage_anchors[node], links = markdown(body, node, gaps)
            except UnicodeDecodeError:
                gaps.append(issue("INVALID_MARKDOWN", repo=key, path=name, purpose=purpose))
                continue
            stage_sources.append((*node, links))
    check_links(stage_sources, allowed, stage_anchors, gaps, audit, "staged")
    for gap in gaps:
        source = gap.get("source", gap.get("path"))
        issues.append(dict(gap, layer="staged", blob=index.get((gap["repo"], source))))


def inputs(selection, plan, view, visible, changes, index, issues, audit):
    declared = plan["documents"]
    require(isinstance(declared, dict) and declared, "missing document bindings")
    require(isinstance(plan["changes"], list) and isinstance(plan["dependencies"], list),
            "invalid changes or dependencies")
    check_names(selection, plan, visible, index, changes)
    sources, allowed, anchors, observed = [], set(), {}, []
    if view["status"] != "OK":
        issues.append(issue("DOCUMENTS_INCOMPLETE", status=view["status"]))
    for purpose in sorted(declared.keys() | view["purposes"].keys()):
        record = view["purposes"].get(purpose, {})
        for gap in record.get("issues", []):
            issues.append(issue("DOCUMENT_GAP", purpose=purpose, gap=gap))
        if purpose not in declared:
            issues.append(issue("UNDECLARED_DOCUMENT", purpose=purpose))
            continue
        pin = declared[identifier(purpose)]
        fields(pin, "repo version")
        key = identifier(pin["repo"])
        require(key in selection.repos, "invalid document repository")
        if identifier(pin["version"]) != record.get("current"):
            issues.append(issue("VERSION_MISMATCH", purpose=purpose, expected=pin["version"],
                                current=record.get("current")))
            continue
        node = (purpose, key, None)
        allowed.add(node)
        anchors[node], links = markdown(record["selected"]["text"], node, issues)
        sources.append((*node, links))

    skills = set()
    for item in plan["dependencies"]:
        fields(item, "repo path purpose kind sha256")
        key, name = location(selection, item)
        purpose = identifier(item["purpose"])
        node = (purpose, key, name)
        require(purpose in declared and node not in allowed and name != "@original",
                "duplicate or unknown dependency")
        allowed.add(node)
        kind = item["kind"]
        require(kind in ("markdown", "input", "command", "capability"), "invalid dependency kind")
        if kind == "capability":
            skills.add((key, name))
        expected = ds.sha(item["sha256"])
        details = dict(repo=key, path=name, purpose=purpose, kind=kind)
        try:
            with ds.reader(selection.repos[key] / name, selection.dependency_guard) as (f, info):
                raw = f.read()
        except (FileNotFoundError, NotADirectoryError):
            issues.append(issue("MISSING_DEPENDENCY", **details))
            observed.append(dict(**details, sha256=None))
            continue
        digest = hashlib.sha256(raw).hexdigest()
        observed.append(dict(**details, sha256=digest, mode=info.st_mode, git_visible=(key, name) in visible))
        if digest != expected:
            issues.append(issue("DEPENDENCY_CHANGED", **details))
        if not raw or not ds.visible_text(raw.decode("utf-8", errors="replace")):
            issues.append(issue("EMPTY_DEPENDENCY", **details))
        if kind == "command" and not (info.st_mode & 0o100):
            issues.append(issue("NOT_EXECUTABLE", **details))
        anchors[node] = set()
        if kind in ("markdown", "capability") or name.lower().endswith(".md"):
            try:
                anchors[node], links = markdown(raw.decode("utf-8"), node, issues)
            except UnicodeDecodeError:
                issues.append(issue("INVALID_MARKDOWN", **details))
                continue
            sources.append((*node, links))
    # A registered changed Markdown file is itself an entry, even without a dependency pin.
    for row in plan["changes"]:
        key, name = location(selection, row)
        if not name.casefold().endswith(".md"):
            continue
        roles = row.get("purposes")
        if "exception" in row:
            if any(n[1:] == (key, name) for n in allowed):
                continue  # Already inspected as an explicit dependency.
            roles = ["@file"]
        for purpose in roles:
            node = (purpose, key, name)
            if node in allowed:
                continue
            allowed.add(node)
            if (key, name) not in visible:
                continue
            with ds.reader(selection.repos[key] / name, selection.dependency_guard) as (f, _):
                raw = f.read()
            try:
                body = raw.decode("utf-8")
                if not ds.visible_text(body):
                    issues.append(issue("EMPTY_MARKDOWN", repo=key, path=name, purpose=purpose))
                anchors[node], links = markdown(body, node, issues)
            except UnicodeDecodeError:
                issues.append(issue("INVALID_MARKDOWN", repo=key, path=name, purpose=purpose))
                continue
            sources.append((*node, links))
    for repo, name in sorted(visible - skills):
        if Path(name).name.casefold() == "skill.md":
            issues.append(issue("UNDECLARED_CAPABILITY", repo=repo, path=name))
    check_links(sources, allowed, anchors, issues, audit)
    staged_links(selection, plan, changes, index, allowed, sources, anchors, observed, issues, audit)
    return observed


def reconcile(selection, plan, changes, context, issues):
    registrations = {}
    require(isinstance(plan["changes"], list), "invalid change list")
    for row in plan["changes"]:
        key = location(selection, row)
        require(key not in registrations, "duplicate registration")
        if "exception" in row:
            fields(row, "repo path exception")
            grant = row["exception"]
            fields(grant, "reason by at change_sha256")
            ds.text(grant["by"])
            ds.text(grant["reason"])
            ds.timestamp(grant["at"])
            ds.sha(grant["change_sha256"])
        else:
            fields(row, "repo path purposes")
            roles = row["purposes"]
            require(isinstance(roles, list) and roles and len(set(roles)) == len(roles)
                    and set(roles) <= plan["documents"].keys(), "invalid affected documents")
        registrations[key] = row
    report = []
    for change in changes:
        ref = {k: change[k] for k in ("repo", "path")}
        row = registrations.pop((ref["repo"], ref["path"]), None)
        if change["working"] == ["ignored_dir"]:
            issues.append(issue("IGNORED_REPLACEMENT", kind="directory", **ref))
        elif change["working"] == ["ignored"] and not any(
                d["repo"] == ref["repo"] and d["path"] == ref["path"] for d in plan["dependencies"]):
            issues.append(issue("IGNORED_REPLACEMENT", **ref))
        identity = ds.digest([context, change])
        if row is None:
            issues.append(issue("UNREGISTERED_CHANGE", **ref))
        elif "exception" in row:
            if row["exception"]["change_sha256"] != identity:
                issues.append(issue("EXPIRED_EXCEPTION", **ref))
        else:
            required = {d["purpose"] for d in plan["dependencies"]
                        if d["repo"] == ref["repo"] and d["path"] == ref["path"]}
            for purpose in sorted(required.difference(row["purposes"])):
                issues.append(issue("UNDECLARED_IMPACT", purpose=purpose, **ref))
        report.append(dict(**change, registration=row, change_sha256=identity))
    for key, name in sorted(registrations):
        issues.append(issue("OBSOLETE_REGISTRATION", repo=key, path=name))
    return report


def evidence(folder, guard, plan, plan_hash, fingerprint, issues):
    expected = plan["tests"]
    require(isinstance(expected, list) and expected and len(set(expected)) == len(expected)
            and all(identifier(t) for t in expected), "invalid expected test set")
    suite = identifier(plan["suite"])
    report = dict(suite=suite, expected=expected, present=False, observed=[], matching=False)
    try:
        receipt, report["receipt_sha256"] = ds.load(folder / "receipt.json", guard=guard)
        fields(receipt, "scope evidence_sha256")
        require(receipt["scope"] == plan["scope"], "wrong receipt scope")
        digest = ds.sha(receipt["evidence_sha256"])
        result, actual = ds.load(folder / "results.json", guard=guard)
    except FileNotFoundError as exc:
        issues.append(issue("MISSING_EVIDENCE", file=Path(exc.filename).name))
        return report
    report.update(present=True, evidence_sha256=actual)
    if actual != digest:
        issues.append(issue("EVIDENCE_MISMATCH"))
        return report
    fields(result, "scope suite plan_sha256 input_sha256 end_input_sha256 tested_at exit results")
    ds.timestamp(result["tested_at"])
    require(result["scope"] == plan["scope"] and result["suite"] == suite, "wrong evidence binding")
    if ds.sha(result["plan_sha256"]) != plan_hash:
        issues.append(issue("PLAN_CHANGED"))
    if ds.sha(result["input_sha256"]) != fingerprint:
        issues.append(issue("STALE_EVIDENCE"))
    if ds.sha(result["end_input_sha256"]) != result["input_sha256"]:
        issues.append(issue("UNSTABLE_INPUT"))
    require(type(result["exit"]) is int and isinstance(result["results"], list), "invalid result")
    if result["exit"] != 0:
        issues.append(issue("RUNNER_ERROR", exit=result["exit"]))
    counts = Counter()
    for row in result["results"]:
        fields(row, "test outcome")
        name = identifier(row["test"])
        counts[name] += 1
        if name not in expected:
            issues.append(issue("UNEXPECTED_TEST", test=name))
        if row["outcome"] != "PASS":
            issues.append(issue("TEST_NOT_PASSED", test=name, outcome=ds.text(row["outcome"])))
    for name in expected:
        if not counts[name]:
            issues.append(issue("MISSING_TEST", test=name))
    for name in sorted(counts):
        if counts[name] > 1:
            issues.append(issue("DUPLICATE_RESULT", test=name))
    report.update(observed=result["results"], tested_at=result["tested_at"], exit=result["exit"],
                  matching=result["input_sha256"] == result["end_input_sha256"] == fingerprint
                  and result["plan_sha256"] == plan_hash)
    return report


def inspect(selection):
    guard = selection.boundary.receipt_file
    scope = {**selection.binding, "target": selection.target}
    folder = selection.boundary.local("checks/" + scope["change"])
    result = {"schema": SCHEMA, "scope": scope, "access": "READ_ONLY", "verdict": "BLOCKED"}
    try:
        plan, revision = ds.load(folder / "plan.json", guard=guard)
    except FileNotFoundError:
        status = selection.read()
        return dict(result, issues=[issue("MISSING_PLAN")], decision=status["decision"],
                    prior_verification=status["verification"])
    fields(plan, "schema scope baseline documents dependencies changes suite tests")
    require(plan["schema"] == "check-plan/1" and plan["scope"] == scope, "wrong plan binding")
    repos, changes, visible, observations, index, permissions = impact_git.collect(
        selection, plan["baseline"])
    view = documents.inspect(selection)
    issues = []
    links = []
    dependencies = inputs(selection, plan, view, visible, changes, index, issues, links)
    reported = {(item["repo"], item["path"]) for item in permissions}
    for dependency in dependencies:
        if dependency["sha256"] is None:
            continue
        key = dependency["repo"], dependency["path"]
        mode = stat.S_IMODE(dependency["mode"])
        if key not in reported and (not dependency["git_visible"] or mode not in (0o644, 0o755)):
            permissions.append(dict(repo=key[0], path=key[1], mode=oct(mode)))
            reported.add(key)
    document_hash = ds.digest({k: v for k, v in view.items() if k != "directory"})
    context = ds.digest([scope, plan["baseline"], plan["documents"], document_hash,
                         plan["dependencies"], dependencies])
    entries = reconcile(selection, plan, changes, context, issues)
    fingerprint = ds.digest(["strict-input/1", context, repos, observations, selection.scopes])
    proof = evidence(folder, guard, plan, revision, fingerprint, issues)
    prior = observations["verification"]
    if (prior.get("suite") == plan["suite"] and prior["applicability"] == "MATCH"
            and prior["verdict"] == "FAIL"):
        issues.append(issue("CONFLICTING_PRIOR_FAILURE", suite=plan["suite"]))
    if not issues:
        result["verdict"] = "PASS"
    return dict(result, repositories=repos, changes=entries, permissions=permissions,
                documents=plan["documents"], references=links,
                coverage=dict(visible_files=len(visible), explicit_dependencies=len(dependencies),
                              unregistered=[i for i in issues if i["code"].startswith(
                                  ("UNREGISTERED_", "UNDECLARED_"))],
                              unknown=["undeclared ignored files", "dynamic references",
                                       "unsupported markup", "external URLs"]),
                prior_verification=observations["verification"], decision=observations["decision"],
                document_sha256=document_hash, dependencies=dependencies, evidence=proof,
                plan_sha256=revision, input_sha256=fingerprint, issues=issues)


def query(registry, project, change):
    registry = Path(registry).absolute()
    data, before = ds.load(registry, guard=ds.local_path)
    selected = portfolio.select(data, registry.parent, project, change)
    report = inspect(selected)
    require(inspect(selected) == report, "inputs changed during strict check")
    require(ds.load(registry, guard=ds.local_path)[1] == before, "registry changed during check")
    return report


def pass_count(proof):
    counts = Counter(r["test"] for r in proof["observed"])
    ran = {r["test"] for r in proof["observed"] if r["outcome"] == "PASS"
           and counts[r["test"]] == 1}
    expected = set(proof["expected"])
    return f"{len(expected & ran)}/{len(expected)}"


def summary(report):
    scope = report["scope"]
    lines = [f"{scope['project']} · {scope['change']}  {report['verdict']}"]
    prior = report["prior_verification"]
    lines.append(f"Decision {report['decision']['state']}  Previous verification {prior['verdict']} / "
                 f"{prior['applicability']}  A check grants no permission to resume or release.")
    for item in report.get("permissions", []):
        lines.append(f"Current mode {item['repo']}/{item['path']} {item['mode']}  Git tracks only the executable bit")
    for item in report.get("changes", []):
        row = item["registration"]
        label = "Unregistered" if not row else ", ".join(row.get("purposes", ["exemption requested"]))
        layers = " ".join(k + "/" + v["kind"] for k, v in item["layers"].items())
        lines.append(f"{item['repo']}/{item['path']}  {layers}  {label}")
    if "evidence" in report:
        proof = report["evidence"]
        lines.append(f"Passing checks {pass_count(proof)}  "
                     f"Version match {'yes' if proof['matching'] else 'unconfirmed'}")
    for gap in report["issues"]:
        lines.append(gap["code"] + "  " + " ".join(f"{k}={v}" for k, v in gap.items() if k != "code"))
    return "\n".join(map(ds.display, lines))


def main():
    try:
        args = sys.argv[1:]
        require(len(args) == 2 or (len(args) == 3 and args[-1] == "--text"),
                "usage: project-check PROJECT CHANGE [--text]")
        result = query(ds.BASE / "portfolio.json", *args[:2])
        print(summary(result) if len(args) == 3 else json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["verdict"] == "PASS" else 2
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"schema": SCHEMA, "verdict": "ERROR", "error": str(exc) or type(exc).__name__}))
        return 1
