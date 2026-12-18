"""Explicit, read-only portfolio selection. Only the local registry grants scope."""
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

import devstatus as ds
from devstatus import require, text

SCHEMA = "devstatus-portfolio/1"


def canonical(path):
    # Match case and normalization aliases conservatively, including on APFS.
    return Path(unicodedata.normalize("NFD", str(path).casefold()))


def within(root, path):
    return root == path or root in path.parents


def distinct(paths, message):
    seen = []
    for value in paths:
        path = canonical(value)
        require(not any(within(p, path) or within(path, p) for p in seen), message)
        seen.append(path)


def identifier(value):
    require(re.fullmatch(r"[\w][\w.-]*", text(value)), "invalid identifier")
    return value


def relative(value):
    path = Path(text(value))
    require(path.parts and not path.is_absolute() and ".." not in path.parts
            and str(path) == value, "path outside project permission")
    return path


def no_links(path):
    ds.local_path(path)


def project_root(base, raw):
    value = Path(text(raw))
    require(value.parts and not value.is_absolute() and ".." not in value.parts
            and str(value) == raw, "ambiguous project root")
    return base / value


@dataclass(frozen=True)
class Boundary:
    root: Path
    denied: tuple

    def __call__(self, path):
        require(within(self.root, path) and ".." not in path.parts, "outside project")
        key = canonical(path)
        require(not any(within(d, key) for d in self.denied), "path outside project permission")

    def local(self, value):
        path = self.root / relative(value)
        self(path)
        no_links(path)
        return path

    def receipt_file(self, path):
        self(path)
        no_links(path)
        require(".git" not in canonical(path.relative_to(self.root)).parts,
                "receipt inside Git metadata")


@dataclass(frozen=True)
class Selection:
    binding: dict
    boundary: Boundary
    repos: dict
    scopes: dict
    record: Path
    target: str
    required_decisions: dict

    def input_guard(self, path):
        """A colocated Git root must keep task records out of the Git inputs."""
        self.boundary(path)
        root = self.boundary.root
        if root in self.repos.values():
            for reserved in (root / "documents", root / "checks", self.record.parent):
                require(not within(canonical(reserved), canonical(path)),
                        "Git input overlaps task records: " + str(path.relative_to(root)))

    def dependency_guard(self, path):
        self.input_guard(path)
        self.boundary.receipt_file(path)

    def scan(self):
        return [ds.snapshot(key, {"root": str(repo.relative_to(ds.BASE))}, self.scopes.get(key), guard=self.input_guard)
                for key, repo in self.repos.items()]

    def read(self):
        repos = self.scan()
        # A passing test for a different target or repository mapping cannot transfer.
        paths = {k: str(p.relative_to(self.boundary.root)) for k, p in self.repos.items()}
        context = {**self.binding, "target": self.target, "paths": paths}
        view = ds.workspace(context, repos)
        records = ds.observations(self.record, self.binding, self.target, view,
                                  guard=self.boundary.receipt_file)
        return {"workspace": view, **records}


def select(registry, base, project_id, change_id):
    require(set(registry) == {"schema", "projects"} and registry["schema"] == "portfolio/1",
            "invalid portfolio registry")
    projects = registry["projects"]
    require(isinstance(projects, dict) and projects, "empty portfolio")
    project = projects[identifier(project_id)]
    require(isinstance(project, dict) and set(project) ==
            {"root", "deny", "repositories", "changes"}, "invalid project")
    change = project["changes"][identifier(change_id)]
    required = {"requires", "records", "target"}
    require(isinstance(change, dict) and required <= change.keys() <= required | {"scope", "required_decisions"},
            "invalid change")
    decisions = change.get("required_decisions", {})
    require(isinstance(decisions, dict), "invalid decision inventory")
    seen = set()
    for purpose, keys in decisions.items():
        identifier(purpose)
        require(isinstance(keys, list) and keys, "invalid decision inventory")
        for value in keys:
            key = identifier(value).casefold()
            require(key not in seen, "duplicate required decision")
            seen.add(key)
    target = identifier(change["target"])
    members = change["requires"]
    require(isinstance(members, list) and members and len(set(members)) == len(members),
            "invalid repository membership")
    scopes = change.get("scope", {})
    require(isinstance(scopes, dict) and ("scope" not in change or set(scopes) == set(members))
            and all(isinstance(v, list) and v for v in scopes.values()), "invalid task scope")

    # Compare declarations without touching other projects' files.
    roots = {identifier(k): project_root(base, p["root"])
             for k, p in projects.items()}
    distinct(roots.values(), "overlapping project roots")
    root = roots[project_id]
    if base == ds.BASE and (base / ".git").is_dir():
        require(all(p == base / ".local" / "portfolio-demo-v3" / k for k, p in roots.items()),
                "project outside local examples")
    no_links(root)
    require(isinstance(project["deny"], list), "invalid deny list")
    boundary = Boundary(root, tuple(canonical(root / relative(d)) for d in project["deny"]))
    repos = {}
    for key in sorted(members):
        config = project["repositories"][identifier(key)]
        require(isinstance(config, dict) and set(config) == {"root"}, "invalid repository")
        repos[key] = root if config["root"] == "." else boundary.local(config["root"])
    distinct(repos.values(), "overlapping repository roots")
    record = boundary.local(change["records"])
    boundary.receipt_file(record)
    if root in repos.values():
        require(record.parent != root, "colocated repository needs a separate record directory")
        distinct([root / "documents", root / "checks", record.parent], "overlapping task records")
    else:
        distinct([*repos.values(), root / "documents", root / "checks", record],
                 "overlapping repository or record paths")
    return Selection({"project": project_id, "change": change_id}, boundary,
                     repos, scopes, record, target, decisions)


def query(registry_path, project_id, change_id):
    registry_path = Path(registry_path).absolute()
    registry, revision = ds.load(registry_path, guard=no_links)
    selection = select(registry, registry_path.parent, project_id, change_id)
    result = selection.read()
    require(selection.read() == result, "workspace or records changed during query")
    require(ds.load(registry_path, guard=no_links)[1] == revision, "registry changed during query")
    ds.relative_status(result, selection.boundary.root)
    return status_result(selection.binding, revision, result)


def status_result(binding, revision, result):
    return {"schema": SCHEMA, **binding, "registry_sha256": revision,
            "access": {"role": "reader", "actions": []}, **result}


def summary(result):
    v, d, runtime = result["verification"], result["decision"], result["runtime"]
    repos = ", ".join(r["id"] for r in result["workspace"]["repositories"])
    return "\n".join(map(ds.display, [
        f"{result['project']} · {result['change']}  Repositories {repos}  Target {runtime['target']}",
        f"Previous verification {v['verdict']} / {v['applicability']}  Evidence {v.get('evidence_status', 'unknown')}",
        f"Decision {d['state']}  Live version {runtime['live']}  A query grants no permission to execute or release.",
        f"Receipt {result['source']['path']}  Input {result['workspace']['input_sha256']}"]))


def main():
    try:
        args = sys.argv[1:]
        human = args[-1:] == ["--text"]
        if human:
            args.pop()
        require(len(args) == 2, "usage: project-status PROJECT CHANGE [--text]")
        result = query(ds.BASE / "portfolio.json", *args)
        print(summary(result) if human else json.dumps(result, indent=2, ensure_ascii=False))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"schema": SCHEMA, "error": str(exc) or type(exc).__name__}))
        raise SystemExit(2)
