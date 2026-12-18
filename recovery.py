"""Rehearse an authorized synthetic task in a disposable, empty local directory."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time

import devstatus as ds
from devstatus import require
import documents
import handoff
import materials
import portfolio

SCHEMA = "devstatus-rehearsal/1"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def git_objects(root, head, files, boundary):
    """Rebuild reachable ordinary files only, never import a Git directory or config."""
    objects = {}
    index = []
    paths = []
    if head:
        for commit in ds.git(root, "rev-list", head).decode().splitlines():
            tree = ds.git(root, "rev-parse", commit + "^{tree}").decode().strip()
            objects[commit] = "commit"
            objects[tree] = "tree"
            for row in ds.git(root, "ls-tree", "-rtz", commit).split(b"\0")[:-1]:
                metadata, path = row.split(b"\t", 1)
                mode, kind, oid = metadata.decode("ascii").split()
                require((kind, mode) in (("tree", "040000"), ("blob", "100644"), ("blob", "100755")),
                        "unsupported historical entry")
                boundary(root / portfolio.relative(os.fsdecode(path)))
                objects[oid] = kind
    for name, entry in files.items():
        if entry[0]:
            mode, oid, stage = entry[0].split()
            require(stage == "0", "unmerged index")
            objects[oid] = "blob"
            index.append((mode, oid, name))
        if entry[1]:
            paths.append(name)
    data = {oid: (kind, ds.git(root, "cat-file", kind, oid)) for oid, kind in objects.items()}
    ref = ds.git(root, "symbolic-ref", "--quiet", "HEAD", missing=True)
    branch = ref.rstrip(b"\n").decode() if ref else None
    require(branch is None or branch.startswith("refs/heads/"), "unsupported HEAD reference")
    return dict(head=head, branch=branch, index=index, objects=data, paths=paths, excluded=[],
                format=ds.git(root, "rev-parse", "--show-object-format").decode().strip())


def capture(registry, project, task):
    registry = Path(registry).absolute()
    original = handoff.query(registry, project, task)
    config, revision = ds.load(registry, guard=ds.local_path)
    selected = portfolio.select(config, registry.parent, project, task)
    boundary = selected.boundary
    root = boundary.root
    require(root.is_relative_to(ds.BASE / ".local/portfolio-demo-v3") or
            root.relative_to(ds.BASE).parts[0].startswith(".test-"), "not a local example")
    row = config["projects"][project]
    reduced = dict(root="sample", deny=row["deny"], changes={task: row["changes"][task]},
                   repositories={k: row["repositories"][k] for k in selected.repos})
    snapshot = dict(schema="portfolio/1", projects={project: reduced})
    files, repos, spellings = {}, {}, {}

    def include(path, expected=None, *, public=False):
        key = ("public/" + str(path.relative_to(materials.ROOT)) if public else
               "sample/" + str(path.relative_to(root)))
        require(spellings.setdefault(portfolio.canonical(key), key) == key,
                "aliased recovery source: " + key)
        guard = ds.local_path if public else boundary.receipt_file
        with ds.reader(path, guard) as (stream, info):
            raw = stream.read()
        mode = stat.S_IMODE(info.st_mode)
        require(mode <= 0o777 and mode & 0o400, "unsupported source permissions")
        require(expected is None or sha(raw) == expected, "unverified original: " + key)
        require(key not in files or files[key] == (mode, raw), "source changed during capture")
        files[key] = (mode, raw)

    for key, repo in selected.repos.items():
        inventory = {}
        snap = ds.snapshot(key, dict(root=str(repo.relative_to(ds.BASE))),
                           guard=selected.input_guard, inventory=inventory)
        package = git_objects(repo, snap["head_sha"], inventory, selected.input_guard)
        for name in package["paths"]:
            include(repo / name, inventory[name][3])
        repos[key] = package

    if original["records"]["sha256"]:
        include(selected.record, original["records"]["sha256"])
        for result in (original["verification"], original["runtime"]["last_observation"]):
            if result and "evidence" in result:
                include(selected.record.parent / portfolio.relative(result["evidence"]),
                        result["evidence_sha256"])

    reader = documents.Originals(selected)
    catalog, digest = reader.catalog()
    require(digest == original["documents"]["catalog_sha256"], "catalog changed during capture")
    require(catalog is not None or not selected.required_decisions,
            "missing catalog for registered decisions")
    if catalog:
        for decision in original["adoption"].values():
            for gap in decision["issues"]:
                if gap["reason"] == "MISSING_DECISION_ENTRY":
                    raise ValueError("missing registered decision: " + gap["id"])

        def evidence(ref):
            include(reader.folder / portfolio.relative(ref["path"]), ds.sha(ref["sha256"]))
        if reader.base_digest:
            include(reader.folder / "catalog.json", reader.base_digest)
        for path, expected in reader.extra_files.items():
            include(path, expected)
        for item in catalog["decisions"] + catalog["revisions"]:
            evidence(item["source"])
        for item in catalog["revisions"]:
            for pin in item["materials"]:
                materials.local_item(pin)
                include(materials.ROOT / pin["collection"] / "versions" / (pin["version"] + ".json"),
                        pin["sha256"], public=True)
        for trial in original["trials"]:
            if trial["retention"] is not None:
                require(trial["state"] == "RECOVERABLE", "trial not recoverable: " + trial["id"])
                evidence(trial["retention"])
                evidence(trial["entry"])

    check = original["checks"]["report"]
    if "plan_sha256" in check:
        folder = root / "checks" / task
        include(folder / "plan.json", check["plan_sha256"])
        for dependency in check["dependencies"]:
            require(dependency["sha256"] is not None,
                    "missing declared dependency: " + dependency["repo"] + "/" + dependency["path"])
            include(selected.repos[dependency["repo"]] / dependency["path"], dependency["sha256"])
        result = check["evidence"]
        for gap in check["issues"]:
            if gap["code"] == "MISSING_EVIDENCE":
                raise ValueError("missing check evidence: " + gap["file"])
        require(result["present"] and not any(i["code"] == "EVIDENCE_MISMATCH"
                                              for i in check["issues"]), "invalid check evidence")
        include(folder / "receipt.json", result["receipt_sha256"])
        include(folder / "results.json", result["evidence_sha256"])

    # Reproduce the visibility of included inputs, never copy private Git ignore rules.
    for key, repo in selected.repos.items():
        visible = set(repos[key]["paths"])
        prefix = Path("sample") / repo.relative_to(root)
        for name in sorted(files):
            if Path(name).is_relative_to(prefix):
                rel = str(Path(name).relative_to(prefix))
                if rel not in visible:
                    repos[key]["excluded"].append(rel)
    require(ds.load(registry, guard=ds.local_path)[1] == revision, "registry changed during capture")
    require(handoff.query(registry, project, task) == original, "source changed during capture")
    return dict(registry=snapshot, files=files, repos=repos, original=original,
                registry_sha256=revision)


def verify_source(bundle, registry):
    config, digest = ds.load(registry, guard=ds.local_path)
    require(digest == bundle["registry_sha256"], "registry changed during rehearsal")
    scope = bundle["original"]["scope"]
    selected = portfolio.select(config, registry.parent, scope["project"], scope["change"])
    for name, (mode, data) in bundle["files"].items():
        group, rel = name.split("/", 1)
        public = group == "public"
        root = materials.ROOT if public else selected.boundary.root
        guard = ds.local_path if public else selected.boundary.receipt_file
        with ds.reader(root / rel, guard) as (stream, info):
            require(stat.S_IMODE(info.st_mode) == mode and stream.read() == data,
                    "source content or mode changed: " + name)
    for key, root in selected.repos.items():
        ds.independent_repo(root, selected.input_guard)
        ref = ds.git(root, "symbolic-ref", "--quiet", "HEAD", missing=True)
        require((ref.rstrip(b"\n").decode() if ref else None) == bundle["repos"][key]["branch"],
                "source branch changed: " + key)


def feed(repo, args, raw):
    result = subprocess.run([ds.GIT, "-C", str(repo), *args], env=ds.read_env(), input=raw,
                            capture_output=True, timeout=20)
    require(result.returncode == 0, "could not reconstruct Git objects or index")
    return result.stdout.strip().decode()


def restore(bundle, empty):
    """Only used inside a newly allocated rehearsal. No user-supplied output directory."""
    ds.local_path(empty)
    require(empty.parent == ds.BASE and empty.name.startswith(".test-") and not any(empty.iterdir()),
            "expected empty rehearsal directory")
    registry = empty / "portfolio.json"
    with registry.open("xb") as f:
        f.write(json.dumps(bundle["registry"]).encode())
    original = bundle["original"]
    scope = original["scope"]
    selected = portfolio.select(bundle["registry"], empty, scope["project"], scope["change"])
    for key, data in bundle["repos"].items():
        repo = selected.repos[key]
        repo.mkdir(parents=True, exist_ok=False)
        require(data["format"] in ("sha1", "sha256"), "unsupported repository format")
        ds.git(repo, "init", "-q", "--template=", "--object-format=" + data["format"])
        for oid, (kind, raw) in data["objects"].items():
            actual = feed(repo, ["hash-object", "-w", "-t", kind, "--stdin"], raw)
            require(actual == oid, "wrong restored object")
        if data["branch"]:
            ds.git(repo, "symbolic-ref", "HEAD", data["branch"])
        if data["head"]:
            opts = [] if data["branch"] else ["--no-deref"]
            ds.git(repo, "update-ref", *opts, "HEAD", data["head"])
        if data["excluded"]:
            info = repo / ".git/info"
            info.mkdir(exist_ok=True)
            with (info / "exclude").open("xb") as out:
                for rel in data["excluded"]:
                    require("\n" not in rel and "\r" not in rel,
                            "ignored path cannot be represented in Git exclude: " + ds.display(rel))
                    escaped = "".join("\\" + c if c in "\\*?[] " else c for c in rel)
                    out.write(os.fsencode("/" + escaped + "\n"))
        if data["index"]:
            payload = b"".join(f"{mode} {oid}\t".encode() + os.fsencode(name) + b"\0"
                               for mode, oid, name in data["index"])
            feed(repo, ["update-index", "-z", "--index-info"], payload)
    for name, (mode, raw) in bundle["files"].items():
        rel = portfolio.relative(name)
        require(rel.parts[0] in ("sample", "public"), "invalid destination")
        dest = ds.local_path(empty / rel)
        if rel.parts[0] == "sample":
            selected.boundary.receipt_file(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as f:
            f.write(raw)
            os.fchmod(f.fileno(), mode)
    return registry


def restored_state(bundle, folder):
    """Measure Git identities, index and visible worktree on each side of replay."""
    require(ds.load(folder / "portfolio.json", guard=ds.local_path)[0] == bundle["registry"],
            "restored registry differs")
    scope = bundle["original"]["scope"]
    selected = portfolio.select(bundle["registry"], folder, scope["project"], scope["change"])
    measured = {}
    expected = {row["id"]: row for row in bundle["original"]["workspace"]["repositories"]}
    require(selected.repos.keys() == expected.keys() == bundle["repos"].keys(),
            "restored repository membership differs")
    for key, root in selected.repos.items():
        ds.independent_repo(root, selected.input_guard)
        ref = ds.git(root, "symbolic-ref", "--quiet", "HEAD", missing=True)
        branch = ref.rstrip(b"\n").decode() if ref else None
        saved = bundle["repos"][key]
        require(branch == saved["branch"], "restored branch differs: " + key)
        head = ds.git(root, "rev-parse", "--verify", "--quiet", "HEAD", missing=True)
        head = head.strip().decode() if head else None
        require(head == saved["head"] == expected[key]["head_sha"], "restored HEAD differs: " + key)
        index = ds.git(root, "ls-files", "--stage", "-z")
        want = b"".join(f"{mode} {oid} 0\t".encode() + os.fsencode(name) + b"\0"
                        for mode, oid, name in sorted(saved["index"], key=lambda r: os.fsencode(r[2])))
        require(index == want, "restored index differs: " + key)
        snap = ds.snapshot(key, dict(root=str(root.relative_to(ds.BASE))), guard=selected.input_guard)
        require(snap["worktree_digest"] == expected[key]["worktree_digest"]
                and snap["head_sha"] == head, "restored worktree differs: " + key)
        measured[key] = dict(branch=branch, head=head, index_sha256=sha(index),
                             worktree_digest=snap["worktree_digest"])
    return measured


def verify_files(bundle, folder):
    manifest = []
    for name, (mode, data) in sorted(bundle["files"].items()):
        with ds.reader(folder / name, ds.local_path) as (stream, info):
            require(stat.S_IMODE(info.st_mode) == mode and stream.read() == data,
                    "restored content or mode differs: " + name)
        manifest.append(dict(path=name, mode=oct(mode), sha256=sha(data)))
    return manifest


# Start the same handoff entry in an empty cwd with no inherited Python or Git settings.
# The registry and pinned public material root both point at the reconstruction.
REPLAY = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import handoff, materials
registry = Path(sys.argv.pop(1))
materials.ROOT = registry.parent / 'public'
raise SystemExit(handoff.main(registry))
"""


def replay(registry, scope):
    cwd = registry.parent / "empty"
    cwd.mkdir()
    proc = subprocess.run([sys.executable, "-IB", "-c", REPLAY, str(ds.BASE), str(registry),
                           scope["project"], scope["change"]], cwd=cwd, env=ds.read_env(),
                          capture_output=True, timeout=60)
    require(proc.returncode == 0, "reconstructed entry could not read originals")
    require(not any(cwd.iterdir()), "unexpected writes in empty working directory")
    return json.loads(proc.stdout, object_pairs_hook=ds.unique)


def rehearse(registry, project, task):
    registry = Path(registry).absolute()
    bundle = capture(registry, project, task)
    original = bundle["original"]
    entry = None
    with tempfile.TemporaryDirectory(prefix=".test-rehearse-", dir=ds.BASE) as tmp:
        folder = Path(tmp)
        if registry == ds.BASE / "portfolio.json":
            # Also test the installed launch path from a genuinely empty working directory.
            launcher = ds.BASE / "project-handoff"
            with ds.reader(launcher, ds.local_path) as (f, info):
                require(info.st_mode & 0o100, "handoff entry is not executable")
                entry = dict(path=launcher.name, sha256=sha(f.read()), mode=oct(stat.S_IMODE(info.st_mode)))
                proc = subprocess.run([launcher, project, task], cwd=folder, env=ds.read_env(),
                                      capture_output=True, timeout=60)
                require(proc.returncode == 0 and json.loads(proc.stdout, object_pairs_hook=ds.unique)
                        == original, "handoff entry disagrees with original records")
        copy = restore(bundle, folder)
        manifest = verify_files(bundle, folder)
        before = restored_state(bundle, folder)
        rebuilt = replay(copy, original["scope"])
        after = restored_state(bundle, folder)
        require(after == before and verify_files(bundle, folder) == manifest,
                "restored input changed during replay")
        require(rebuilt == original, "handoff differs after recovery")
    require(handoff.query(registry, project, task) == original, "source changed during rehearsal")
    verify_source(bundle, registry)
    return dict(schema=SCHEMA, scope=original["scope"], reproduction="MATCH", entry=entry,
                branches={key: row["branch"] for key, row in after.items()},
                restored_before=before, restored_after=after,
                source_sha256=original["state_sha256"], restored_sha256=rebuilt["state_sha256"],
                files=manifest, manifest_sha256=ds.digest(manifest), temporary_copy="REMOVED",
                strict=rebuilt["checks"]["report"]["verdict"], decision=rebuilt["control"]["state"],
                issues=rebuilt["issues"], release="UNKNOWN", real_clients="NOT_RUN")


# Explicit closure for project-work ask and ask-loop. No demo installers,
# product checkout, bytecode cache or earlier build is available to the child.
START_MODULES = ("devstatus", "portfolio", "materials", "documents", "impact_git",
                 "impact", "handoff", "journal", "task_context")
START_FILES = tuple(name + ".py" for name in START_MODULES) + ("project-work",)
START_SCOPE = dict(project="harbor", change="K4")
START_RESOURCE = "sample/app/fields.json"
START_REQUEST = "resume harbor K4 [spec]"
START_PROFILES = {
    "single/1": dict(command="ask", packet=dict(request=START_REQUEST)),
    "current/2": dict(command="ask-loop", packet=dict(request=START_REQUEST, current=True,
                                                     sync=None, poll="9d318f30cc18ac32")),
}


def startup_tools():
    require(sys.version_info >= (3, 9), "unsupported interpreter")
    return dict(python=sys.version, git=subprocess.check_output(
        [ds.GIT, "--version"], env=ds.read_env(), timeout=10).decode().strip())


def startup_sources():
    # The installed product inventory, maintained separately by repo end, is
    # the pin for each runtime file. Do not derive an allow-list from a directory.
    inventory, _ = ds.load(ds.BASE / ".git/devstatus-files.json",
                           guard=lambda p: ds.local_path(p, metadata=True))
    pins, source = {}, {}
    for name in START_FILES:
        with ds.reader(ds.BASE / name, ds.local_path) as (f, info):
            raw = f.read()
        require(inventory.get(name) == [info.st_mode, sha(raw)], "unapproved runtime: " + name)
        require(info.st_mode & 0o400 and (name != "project-work" or info.st_mode & 0o100),
                "runtime permission mismatch: " + name)
        pins[name] = dict(sha256=sha(raw), mode=oct(stat.S_IMODE(info.st_mode)))
        source[name] = raw.decode("utf-8")
    return dict(schema="devstatus-startup/1", entry="project-work", files=pins,
                loader_sha256=sha(START_CHILD.encode()), order=list(START_MODULES), tools=startup_tools()), source


# The real entry and its imports execute from the verified bytes. __file__
# resolves under the restored data root, so no registry override is needed.
START_CHILD = r"""
import sys, io, types, json, hashlib, subprocess
from pathlib import Path
package = json.load(sys.stdin)
root = Path(sys.argv[1])
if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
        and Path.home() == Path.cwd() and not any(Path.cwd().iterdir())):
    raise SystemExit(3)
source = package["source"]
hashes = {k:hashlib.sha256(v.encode()).hexdigest() for k,v in source.items()}
if hashes != {k:v["sha256"] for k,v in package["runtime"]["files"].items()}:
    raise SystemExit(4)
for name in package["modules"]:
    mod = types.ModuleType(name)
    path = name + ".py"
    mod.__file__ = str(root / path)
    sys.modules[name] = mod
    exec(compile(source[path], mod.__file__, "exec"), mod.__dict__)
import devstatus as ds
tools = dict(python=sys.version, git=subprocess.check_output(
    [ds.GIT,"--version"], env=ds.read_env(), timeout=10).decode().strip())
if ds.BASE != root or tools != package["runtime"]["tools"]:
    raise SystemExit(5)
profile = package["profile"]
entry = str(root / "project-work")
sys.argv = [entry, profile["command"]]
sys.stdin = io.StringIO(json.dumps(profile["packet"])+"\n")
out, sys.stdout = sys.stdout, io.StringIO()
try:
    exec(compile(source["project-work"], entry, "exec"), {"__name__":"__main__", "__file__":entry})
except SystemExit as exc:
    if exc.code != 0:
        raise SystemExit(6)
else:
    raise SystemExit(7)
lines = sys.stdout.getvalue().splitlines()
if len(lines) != 1 or any(Path.cwd().iterdir()):
    raise SystemExit(8)
print(json.dumps(dict(output=json.loads(lines[0], object_pairs_hook=ds.unique),
    cli_sha256=hashlib.sha256(lines[0].encode()).hexdigest(), command=sys.argv[1],
    modules=hashes, tools=tools, isolated=True)), file=out)
"""


def cold_terminal(folder, staged):
    # Never accept executable content or a registry path from a launch profile.
    ds.local_path(folder)
    require(folder.parent == ds.BASE and folder.name.startswith(".test-boot-"), "not a startup fixture")
    runtime, source = startup_sources()
    require(ds.digest(runtime) == staged["build"] and staged["profile"] == START_PROFILES[staged["release"]],
            "unexpected launch binding")
    package = dict(runtime=runtime, source=source, modules=START_MODULES, profile=staged["profile"])
    with tempfile.TemporaryDirectory(prefix=".test-terminal-", dir=ds.BASE) as tmp:
        cwd = Path(tmp)
        env = dict(ds.read_env(), HOME=tmp, TMPDIR=tmp)
        proc = subprocess.run([sys.executable, "-IBS", "-c", START_CHILD, str(folder)],
                              cwd=cwd, env=env, input=json.dumps(package).encode(),
                              timeout=60, capture_output=True)
        require(proc.returncode == 0 and not proc.stderr and not any(cwd.iterdir()),
                "isolated CLI failed or changed empty home")
        return json.loads(proc.stdout, object_pairs_hook=ds.unique)


def startup_data(original, live):
    """Make real, ordered work originals, then restore without the derived index."""
    import journal
    for folder, prefix in ((original, ".test-seed-"), (live, ".test-boot-")):
        ds.local_path(folder)
        require(folder.parent == ds.BASE and folder.name.startswith(prefix) and not any(folder.iterdir()),
                "expected empty startup fixture")
    app = original / "sample/app"
    app.mkdir(parents=True)
    ds.git(app, "init", "-q", "--template=", "--initial-branch=main")
    resource = dict(columns=["title", "date"], layout="local/1")
    change = dict(requires=["app"], target="offline", records="records/K4.json")
    row = dict(root="sample", deny=["private"], changes={"K4": change}, repositories={"app": dict(root="app")})
    registry = dict(schema="portfolio/1", projects={"harbor": row})
    journal.replace(app, "fields.json", resource)
    journal.replace(original, "portfolio.json", registry)
    log = journal.Journal(original / "portfolio.json", "harbor", "K4")
    expected = [
        dict(id="g", kind="REGISTER", actor="registrar", text="Keep two columns", writes=["preview"]),
        dict(id="l", kind="LIMIT", actor="owner", text="Preview only", action="publish"),
        dict(id="c", kind="CHOOSE", actor="worker", text="temporary-choice-72"),
        dict(id="s", kind="START", actor="worker", text="Check title", input="Old Harbor,3")]
    view = log.show()
    for item in expected:
        view = log.update(view["cursor"], dict(item, object="spec"))
    originals = log.read()
    require([e["item"] for e in originals] == [dict(it, object="spec") for it in expected],
            "work inventory mismatch")
    bundle = capture(log.registry, "harbor", "K4")
    require(bundle["registry"] == registry and bundle["files"] == {START_RESOURCE: (0o600, journal.encode(resource))},
            "startup resources incomplete")
    target = journal.Journal(restore(bundle, live), "harbor", "K4")
    target.folder.mkdir(parents=True, mode=0o700)
    for event in originals:
        journal.replace(target.folder, journal.filename(event["n"]), event)
    journal.replace(target.folder, "checkpoint.json", dict(count=len(originals), head=view["head"]))
    recovered = target.show()
    require(recovered["cursor"] == view["cursor"] and recovered["index"] == "MISSING" and
            target.read() == originals, "work restoration mismatch")
    verify_source(bundle, log.registry)
    require(log.show()["cursor"] == view["cursor"], "source work changed")
    return target, bundle, recovered

class Startup:
    """One rehearsal. Package selection cannot change the independent live work anchor."""
    def __init__(self, original, live, expected=None):
        self.runtime, _ = startup_sources()
        self.build = ds.digest(self.runtime)
        require(expected is None or ds.sha(expected) == self.build, "unexpected startup runtime")
        self.log, self.bundle, view = startup_data(original, live)
        self.live, self.anchor, self.version = live, view["cursor"], view["version"]
        self.restored_head = view["head"]
        self.git = restored_state(self.bundle, live)
        self.resources = verify_files(self.bundle, live)
        with ds.reader(self.log.registry, ds.local_path) as (stream, info):
            self.registry_pin = dict(sha256=sha(stream.read()), mode=oct(stat.S_IMODE(info.st_mode)))
        self.active = None
        self.disabled = set()
        self.approved = {k: ds.digest([self.build, k, v, self.resources, self.registry_pin])
                         for k, v in START_PROFILES.items()}

    def stage(self, release):
        require(release in self.approved, "unknown startup profile")
        return dict(release=release, build=self.build, files={k:v.copy() for k,v in self.runtime["files"].items()},
                    tools=self.runtime["tools"].copy(), profile=json.loads(json.dumps(START_PROFILES[release])),
                    resources=[r.copy() for r in self.resources], registry=self.registry_pin.copy(),
                    package=self.approved[release], cursor=self.anchor)

    def verify(self, staged):
        release = staged["release"]
        require(release not in self.disabled, "startup profile revoked")
        require(staged["cursor"] == self.anchor, "outdated work authorization")
        require(staged == self.stage(release) and ds.digest(self.runtime) == self.build,
                "package or version mismatch")
        require(startup_sources()[0] == self.runtime, "runtime drift")
        require(ds.digest([self.build, release, staged["profile"], staged["resources"], staged["registry"]])
                == self.approved[release], "profile drift")
        require(set(os.listdir(self.live)) == {"portfolio.json", "sample", ".local"} and
                set(os.listdir(ds.local_path(self.live / "sample"))) == {"app"} and
                set(os.listdir(ds.local_path(self.live / "sample/app"))) == {".git", "fields.json"},
                "unexpected startup data")
        with ds.reader(self.log.registry, ds.local_path) as (stream, info):
            require(dict(sha256=sha(stream.read()), mode=oct(stat.S_IMODE(info.st_mode))) == self.registry_pin,
                    "registry drift")
        require(verify_files(self.bundle, self.live) == self.resources and
                restored_state(self.bundle, self.live) == self.git, "restored data drift")
        view = self.log.show()
        require(view["cursor"] == self.anchor and view["version"] == self.version, "work anchor changed")
        history = view["state"]["history"]
        pin = ds.load(self.log.folder / "checkpoint.json", guard=ds.local_path)[0]
        require(pin == dict(count=len(history), head=view["head"]), "work checkpoint mismatch")
        for item in history:
            with ds.reader(self.log.folder / item["source"]["file"], ds.local_path) as (stream, info):
                require(stat.S_IMODE(info.st_mode) == 0o600 and sha(stream.read()) == item["source"]["sha256"],
                        "work original or mode mismatch")
        return view

    def activate(self, staged):
        view = self.verify(staged)
        release = staged["release"]
        reply = cold_terminal(self.live, staged)
        require(self.verify(staged)["cursor"] == view["cursor"], "startup changed during read")
        expected = {k: v["sha256"] for k, v in self.runtime["files"].items()}
        require(reply["modules"] == expected and reply["tools"] == self.runtime["tools"] and
                reply["isolated"] is True and reply["command"] == staged["profile"]["command"],
                "terminal runtime mismatch")
        result = reply.pop("output")
        require(sha(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) == reply["cli_sha256"],
                "terminal transport mismatch")
        if release == "current/2":
            query = staged["profile"]["packet"]
            require(set(result) == {"replace", "digest", "poll"} and result["poll"] == query["poll"]
                    and result["digest"] == ds.digest([query["request"], result["replace"]]),
                    "sync protocol mismatch")
            result = result["replace"]
        state = view["state"]
        require(result["schema"] == "devstatus-context/1" and result["status"] == "ANSWERED" and
                result["scope"] == dict(START_SCOPE, target="offline") and result["object"] == "spec" and
                result["source"]["version"] == self.version and result["source"]["head"] == view["head"] and
                result["capture"] == "FORBIDDEN" and result["release"] == "UNKNOWN" and
                result["execution"] == "NOT_GRANTED" and result["pending"] == ["s"] and
                result["active"] == dict(objects={"spec": "g"}, limits={"spec:publish": "l"},
                                         decisions={}, choices=state["choices"]) and
                result["next_step"] == "Outcome unknown. Check the receipt first. Do not retry." and
                result["control"] == view["handoff"]["control"] and result["strict"] == "BLOCKED",
                "terminal work or controls mismatch")
        actual = {r["id"]: r for r in result["events"]}
        require(set(actual) == {"g", "l", "s", "c"} and len(actual) == len(result["events"]) and
                all(actual.get(r["id"]) == r for r in state["history"] if r["id"] in ("g", "l", "s", "c")),
                "terminal evidence mismatch")
        revoked = view["head"] != self.restored_head
        require(("temporary-choice-72" in json.dumps(result, ensure_ascii=False)) != revoked and
                (actual["c"]["applicability"] == "REVOKED" if revoked else actual["c"]["active"]),
                "authorization not reflected in terminal")
        self.active = release
        return dict(profile=release, package=staged["package"], work_head=view["head"],
                    work_version=self.version, index=view["index"], access_revoked=revoked,
                    limits=result["active"]["limits"], pending=result["pending"],
                    originals=[r["source"] for r in state["history"]],
                    strict=result["strict"], terminal=reply)

    def disable(self, release):
        require(release in self.approved, "unknown startup profile")
        self.disabled.add(release)
        if self.active == release:
            self.active = None

    def revoke(self):
        view = self.log.update(self.anchor, dict(id="v", kind="REVOKE", ref="c", actor="owner",
                                                object="spec", text="Revoke access to temporary choice"))
        self.anchor = view["cursor"]
        return view["head"]


def rehearse_startup(expected=None):
    with tempfile.TemporaryDirectory(prefix=".test-seed-", dir=ds.BASE) as seed, \
         tempfile.TemporaryDirectory(prefix=".test-boot-", dir=ds.BASE) as boot:
        session = Startup(Path(seed), Path(boot), expected)
        checks, runs = {}, {}

        def reject(name, image, reason):
            previous = session.active
            try:
                session.activate(image)
            except ValueError as error:
                require(str(error) == reason and session.active == previous, "unexpected rejection: " + name)
                checks[name] = dict(reason=reason, retained=previous)
            else:
                raise ValueError("unexpected activation: " + name)

        old, new = "single/1", "current/2"
        original = session.stage(old)
        runs["restore"] = session.activate(original)
        for name, field, missing in (("missing_module", "files", "documents.py"),
                                     ("missing_tool", "tools", "git")):
            bad = session.stage(new)
            del bad[field][missing]
            reject(name, bad, "package or version mismatch")
        reject("missing_resource", dict(session.stage(new), resources=[]), "package or version mismatch")
        reject("wrong_version", dict(session.stage(new), build="0"*64), "package or version mismatch")
        runs["failed_upgrade_recovery"] = session.activate(session.stage(old))
        runs["upgrade"] = session.activate(session.stage(new))
        head = session.revoke()
        runs["current_after_revocation"] = session.activate(session.stage(new))
        reject("stale_backup", original, "outdated work authorization")
        session.disable(new)
        reject("disabled_profile", session.stage(new), "startup profile revoked")
        runs["rollback"] = session.activate(session.stage(old))
        require(runs["rollback"]["work_head"] == head and runs["rollback"]["access_revoked"],
                "rollback restored an old permission")
        return dict(schema="devstatus-startup-rehearsal/1", scope=START_SCOPE, status="MATCH",
                    build=session.build, runtime=session.runtime, profiles=session.approved, contracts=START_PROFILES,
                    registry=session.registry_pin, resources=session.resources, restored_git=session.git,
                    original_head=session.restored_head,
                    current_head=head, runs=runs, rejected=checks, release="UNKNOWN", execution="NOT_GRANTED",
                    coverage="SYNTHETIC_CLI_PROFILES_ONLY", real_clients="NOT_RUN")


# One private, temporary receiver. These are logical data cells, never filenames
# or Git branches. Both simulated branches operate on the same target cells.
CELLS = {"sheet": ("heading", "field"), "sheet/heading": ("heading",),
         "sheet/field": ("field",), "notes": ("note",)}
WORKERS = ("worker-a", "worker-b")
RECEIVER_SCOPE = "LOCAL_SYNTHETIC_RECEIVER_ONLY"


def receiver_version(state, scope):
    require(scope in CELLS, "unknown synthetic scope")
    return dict(input_sha256=ds.digest(state["input"]),
                target_sha256=ds.digest({k: state["target"].get(k) for k in CELLS[scope]}))


class ReceiveTrial:
    """A single writer and fresh disk reads. No file, program or destination is supplied by clients."""
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix=".test-receiver-", dir=ds.BASE)
        self.folder = ds.local_path(Path(self.tmp.name))
        self.lock = threading.Lock()
        self.keys = {role: secrets.token_hex(24) for role in ("owner", "sender", "inspector", *WORKERS)}
        self.head = None
        self._commit(dict(input=dict(revision=1, title="Sample title"), jobs={}, target={}, audit=[]))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.keys.clear()
        self.tmp.cleanup()

    def _read(self):
        with ds.reader(self.folder / "receiver.json", ds.local_path) as (f, statrow):
            raw = f.read()
            require(stat.S_IMODE(statrow.st_mode) == 0o600 and sha(raw) == self.head, "receiver state unconfirmed")
        return json.loads(raw, object_pairs_hook=ds.unique)

    def _commit(self, state, deadline=None):
        # Authority, lock reservations, acceptance record and the actual target
        # are published together. Neither a staged object nor a lost reply commits twice.
        raw = json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
        pending = ".pending-" + secrets.token_hex(12)
        with ds.directory_fd(self.folder) as fd:
            with os.fdopen(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd), "wb") as out:
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
            if self.head is not None:
                self._read()
            if deadline is not None:
                require(time.monotonic_ns() < deadline, "expired")
            os.replace(pending, "receiver.json", src_dir_fd=fd, dst_dir_fd=fd)
            self.head = sha(raw)
            os.fsync(fd)

    def call(self, key, request):
        with self.lock:
            role = next((r for r,k in self.keys.items() if isinstance(key, str) and secrets.compare_digest(k, key)), None)
            require(role is not None, "unknown trial identity")
            data = json.loads(json.dumps(request, allow_nan=False))
            require(isinstance(data, dict), "expected receiver command")
            state = self._read()
            result = self._apply(role, data, state)
            return dict(result, scope_policy=RECEIVER_SCOPE, independent_review="NOT_VERIFIED",
                        release="NOT_GRANTED", external_execution="NOT_GRANTED")

    @staticmethod
    def _status(job, state, *, at=None, history=None):
        root = job["grant"]["root"]
        receipt = job.get("receipt")
        status = ("STOP_PENDING" if job["unknown"] else "REVOKED" if job["revoked"] else job["phase"])
        selected = [k for k,v in state["target"].items() if v["root"] == root]
        usable = bool(receipt and not job["unknown"] and not job["revoked"] and
                      set(selected) == set(CELLS[job["grant"]["scope"]]) and
                      receipt["input_sha256"] == ds.digest(state["input"]))
        return dict(status=status, grant=job["grant"], generation=job["generation"],
                    expired=(time.monotonic_ns() if at is None else at) >= job["deadline"], deadline_ns=job["deadline"],
                    held=job["held"], revoked=job["revoked"], eligible=usable,
                    candidate_sha256=job.get("candidate_sha256"), bytes_used=job.get("bytes_used", 0),
                    result="UNKNOWN" if job["unknown"] else "ACCEPTED" if receipt else "NOT_ACCEPTED",
                    receipt=None if job["unknown"] else receipt,
                    history=history if history is not None else [e for e in state["audit"] if e["root"] == root])

    def _apply(self, role, data, state):
        op = data.pop("op")
        jobs = state["jobs"]
        seq = len(state["audit"])+1
        if op in ("inventory", "patrol", "exit-check"):
            require(role in ("owner", "inspector"), "read coordinator role required")
            return coordinate(self, op, data, state)
        if op == "inspect":
            documents.fields(data, "scope")
            scope = data["scope"]
            version = receiver_version(state, scope)
            cells = {}
            for cell in CELLS[scope]:
                row = state["target"].get(cell)
                if row and self._status(jobs[row["root"]], state)["eligible"]:
                    cells[cell] = row
            return dict(scope=scope, input=state["input"], visible=cells, **version)
        if op == "revise":
            documents.fields(data, "input_sha256")
            require(role == "owner" and data["input_sha256"] == ds.digest(state["input"]), "not current owner input")
            state["input"]["revision"] += 1
            state["audit"].append(dict(n=seq, root=None, actor=role, op=op, previous=self.head))
            self._commit(state)
            return dict(status="REVISED", input_sha256=ds.digest(state["input"]))
        root = data["root"]
        require(isinstance(root, str) and re.fullmatch("[a-z][a-z0-9-]{0,39}", root), "invalid root")
        ticket = deadline = None
        if op == "grant":
            documents.fields(data, "root worker purpose environment scope branch input_sha256 target_sha256 ttl_ms budget")
            require(role == "owner" and data["worker"] in WORKERS and data["purpose"] == "preview"
                    and data["environment"] == "fixture" and data["branch"] in ("blue", "green"),
                    "synthetic preview grant only")
            require(type(data["budget"]) is int and 1 <= data["budget"] <= 4096 and
                    type(data["ttl_ms"]) is int and 1 <= data["ttl_ms"] <= 300000, "invalid limits")
            if root in jobs:
                require(jobs[root]["grant"] == data, "root already bound")
                return dict(self._status(jobs[root], state), replay=True)
            pins = receiver_version(state, data["scope"])
            require(all(data[k] == value for k,value in pins.items()), "version changed")
            deadline = time.monotonic_ns() + data["ttl_ms"]*1000000
            ticket = secrets.token_hex(24)
            job = jobs[root] = dict(grant=data, permit_hash=sha(ticket.encode()), generation=seq,
                                    deadline=deadline, phase="GRANTED", revoked=False, held=False, unknown=False)
        else:
            require(root in jobs, "unknown root")
            job = jobs[root]
            grant = job["grant"]
            require(role not in WORKERS or role == grant["worker"], "different worker")
            if op == "query":
                documents.fields(data, "root")
                return self._status(job, state)
            generation = data["generation"]
            require(type(generation) is int and generation == job["generation"], "wrong generation")
            if op in ("revoke", "disconnect", "probe", "resolve"):
                documents.fields(data, "root generation" + (" finding" if op == "resolve" else ""))
                require(role == ("inspector" if op == "probe" else "owner"), "wrong control role")
                if op == "revoke":
                    require(not job["revoked"], "already revoked")
                    job["revoked"] = True
                    job["held"] = job["unknown"]
                elif op == "disconnect":
                    require(job["held"] and not job["unknown"], "no live assignment")
                    job.update(unknown=True, revoked=True)
                else:
                    require(job["unknown"], "not pending reconciliation")
                    finding = ds.digest([root, generation, job.get("receipt"), job.get("candidate_sha256"),
                                         receiver_version(state, grant["scope"])])
                    if op == "probe":
                        job["finding"] = finding
                    else:
                        require(job.get("finding") == finding == data["finding"], "inspect actual result first")
                        job.update(unknown=False, held=False)
            else:
                worker = grant["worker"]
                require(op in ("send", "claim", "wake", "stage", "admit", "receive"), "unsupported operation")
                require(role == {"send":"sender", "admit":"owner"}.get(op, worker), "wrong action role")
                fields = "root generation" + ("" if op == "admit" else " permit")
                documents.fields(data, fields + {"stage":" choice", "admit":" sha256", "receive":" sha256"}.get(op,""))
                if op != "admit":
                    require(isinstance(data["permit"], str) and
                            secrets.compare_digest(sha(data["permit"].encode()), job["permit_hash"]), "invalid permit")
                require(not job["unknown"] and not job["revoked"], "worker fenced")
                if op in ("admit", "receive"):
                    require(ds.sha(data["sha256"]) == job.get("candidate_sha256"), "wrong candidate")
                if "receipt" in job:
                    require(op in ("send", "claim", "receive"), "already consumed")
                    return dict(self._status(job, state), replay=True)
                deadline = job["deadline"]
                checked_ns = time.monotonic_ns()
                require(checked_ns < deadline, "expired")
                pins = receiver_version(state, grant["scope"])
                require(all(grant[k] == v for k,v in pins.items()), "version changed")
                phase = job["phase"]
                cells = set(CELLS[grant["scope"]])
                if op == "send":
                    if phase != "GRANTED":
                        return dict(self._status(job, state), replay=True)
                    require(not any(other["held"] and cells.intersection(CELLS[other["grant"]["scope"]])
                                    for other in jobs.values()), "shared write scope reserved")
                    job.update(held=True, phase="SENT")
                elif op == "claim":
                    require(job["held"], "not sent")
                    if phase != "SENT":
                        return dict(self._status(job, state), replay=True)
                    job["phase"] = "CLAIMED"
                elif op == "wake":
                    require(phase in ("CLAIMED","STAGED","ADMITTED"), "not claimed")
                    return self._status(job, state)
                elif op == "stage":
                    require(phase == "CLAIMED" and data["choice"] in ("date","number"), "invalid or repeated candidate")
                    values = dict(heading=state["input"]["title"], field=data["choice"], note="preview-"+data["choice"])
                    candidate = {k:values[k] for k in cells}
                    used = len(json.dumps(candidate, ensure_ascii=False, separators=(",",":")).encode())
                    require(used <= grant["budget"], "budget exceeded")
                    job.update(phase="STAGED", candidate=candidate, bytes_used=used, candidate_sha256=ds.digest(candidate))
                elif op == "admit":
                    require(phase == "STAGED", "no staged candidate")
                    job.update(phase="ADMITTED", admitted=seq)
                else:
                    require(job["held"] and phase == "ADMITTED" and
                            ds.digest(job["candidate"]) == data["sha256"], "candidate not admitted")
                    for cell, value in job["candidate"].items():
                        state["target"][cell] = dict(root=root, generation=generation, value=value, sequence=seq)
                    receipt = dict(root=root, generation=generation, accepted=seq, worker=worker,
                                   admission=job["admitted"], scope=grant["scope"], sha256=job["candidate_sha256"],
                                   checked_ns=checked_ns, deadline_ns=deadline, bytes_used=job["bytes_used"],
                                   budget=grant["budget"],
                                   target_after=receiver_version(state, grant["scope"])["target_sha256"], **pins)
                    job.update(receipt=receipt, held=False, phase="ACCEPTED")
        state["audit"].append(dict(n=seq, root=root, actor=role, op=op,
                                   generation=job["generation"], previous=self.head))
        self._commit(state, deadline)
        result = self._status(job, state)
        if ticket:
            result["permit"] = ticket
        if op == "probe":
            result["finding"] = job["finding"]
        return result


def local_inventory(state, at):
    """Recover the receiver records, including work absent from any caller's list."""
    history = {root: [] for root in state["jobs"]}
    history[None] = []
    for n, event in enumerate(state["audit"], 1):
        require(event["n"] == n, "incomplete audit")
        history[event["root"]].append(event)
    jobs, attachments, pending, controls, target = {}, {}, {}, {}, {}
    for root, job in state["jobs"].items():
        events = history[root]
        row = ReceiveTrial._status(job, state, at=at, history=events)
        grant = row["grant"]
        require(grant["root"] == root and events and events[0]["op"] == "grant" and
                events[0]["n"] == row["generation"] and
                all(e["generation"] == row["generation"] for e in events), "missing grant evidence")
        jobs[root] = dict(row, current=receiver_version(state, grant["scope"]))
        if row["candidate_sha256"]:
            candidate = job["candidate"]
            size = len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode())
            staged = [e["n"] for e in events if e["op"] == "stage"]
            require(len(staged) == 1 and ds.digest(candidate) == row["candidate_sha256"] and
                    size == row["bytes_used"], "missing or different attachment")
            attachments[root] = dict(stage=staged[0], sha256=row["candidate_sha256"], size=size,
                                     source=f"receiver.json#/jobs/{root}/candidate")
        if row["revoked"]:
            controls[root] = [e for e in events if e["op"] in ("revoke", "disconnect", "probe", "resolve")]
            require(controls[root] and controls[root][0]["op"] in ("revoke", "disconnect"),
                    "missing withdrawal evidence")
        # A lease timeout alone never disposes of a reservation or establishes shutdown.
        if row["held"] or (not row["revoked"] and not row["receipt"]):
            pending[root] = dict(generation=row["generation"], status=row["status"], held=row["held"],
                                 worker=grant["worker"], scope=grant["scope"], expired=row["expired"])
    for cell, value in state["target"].items():
        owner = jobs[value["root"]]
        receipt = owner["receipt"]
        require(receipt and receipt["accepted"] == value["sequence"] and
                owner["generation"] == value["generation"] and
                state["jobs"][value["root"]]["candidate"][cell] == value["value"], "unconfirmed target")
        target[cell] = dict(root=value["root"], sequence=value["sequence"], sha256=ds.digest(value),
                            eligible=owner["eligible"])
    return dict(input_sha256=ds.digest(state["input"]), revisions=history[None], jobs=jobs,
                attachments=attachments, pending=pending, controls=controls, target=target)


def patrol(inventory, refs):
    """Only the receiver establishes a task, a reservation or a result."""
    jobs, pending = inventory["jobs"], inventory["pending"]
    seen, duplicates, unresolved = set(), [], []
    for ref in refs:
        key = ref["root"], ref["generation"]
        if key in seen:
            duplicates.append(ref)
        elif key[0] not in jobs or jobs[key[0]]["generation"] != key[1]:
            unresolved.append(ref)
        seen.add(key)
    unlisted = [r for r,p in pending.items() if (r, p["generation"]) not in seen]
    reserved, waiting, expired, changed, lost = {}, {}, [], [], []
    for root, item in pending.items():
        row = jobs[root]
        if item["held"]:
            for cell in CELLS[item["scope"]]:
                require(cell not in reserved, "conflicting reservations")
                reserved[cell] = root
        if item["status"] == "STOP_PENDING":
            lost.append(root)
        if item["expired"]:
            expired.append(root)
        if any(row["grant"][k] != v for k,v in row["current"].items()):
            changed.append(root)
    for root, item in pending.items():
        blockers = {reserved[c] for c in CELLS[item["scope"]] if c in reserved} - {root}
        if blockers:
            waiting[root] = sorted(blockers)
    return dict(duplicate_refs=duplicates, unresolved_refs=unresolved, unlisted_pending=unlisted,
                disconnected=lost, reserved=reserved, blocked_by=waiting, expired=expired,
                changed=changed, isolated_candidates=[r for r in inventory["attachments"] if not jobs[r]["receipt"]])


INVENTORY_CHILD = """
import os, sys, json
if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
        and os.getcwd() == os.path.realpath(os.environ['HOME']) and not os.listdir('.')):
    raise SystemExit(3)
sys.path.insert(0, sys.argv[1])
import recovery
with os.fdopen(int(sys.argv[2]), 'rb') as source:
    raw = source.read()
recovery.require(recovery.sha(raw) == sys.argv[3], 'different receiver')
state = json.loads(raw, object_pairs_hook=recovery.ds.unique)
print(json.dumps(recovery.local_inventory(state, int(sys.argv[4])), separators=(',', ':')))
"""


def cold_inventory(trial, at):
    # Give a fresh interpreter only a read-only descriptor to the pinned receiver record.
    # No caller refs, view, tokens, expected results or arbitrary paths cross this boundary.
    with tempfile.TemporaryDirectory(prefix=".test-inventory-", dir=ds.BASE) as empty:
        with ds.reader(trial.folder / "receiver.json", ds.local_path) as (src, info):
            require(stat.S_IMODE(info.st_mode) == 0o600, "receiver permissions changed")
            fd = src.fileno()
            env = dict(ds.read_env(), HOME=empty, TMPDIR=empty)
            proc = subprocess.run([sys.executable, "-IBS", "-c", INVENTORY_CHILD, str(ds.BASE),
                                   str(fd), trial.head, str(at)], cwd=empty, env=env,
                                   pass_fds=(fd,), stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=10)
        require(proc.returncode == 0 and not proc.stderr and not any(Path(empty).iterdir()),
                "empty inventory rebuild failed")
        return json.loads(proc.stdout, object_pairs_hook=ds.unique)


def inventory_hashes(inventory):
    return {name: {key: ds.digest(value) for key,value in section.items()}
            if isinstance(section, dict) else ds.digest(section) for name,section in inventory.items()}


def coordinate(trial, op, data, state):
    documents.fields(data, "receiver_sha256 refs" if data else "")
    pin, at = trial.head, time.monotonic_ns()
    if data:
        require(data["receiver_sha256"] == pin and isinstance(data["refs"], list), "stale references")
        for ref in data["refs"]:
            documents.fields(ref, "root generation")
            require(isinstance(ref["root"], str) and re.fullmatch("[a-z][a-z0-9-]{0,39}", ref["root"])
                    and type(ref["generation"]) is int and ref["generation"] > 0, "invalid reference")
    inventory = local_inventory(state, at)
    refs = data.get("refs", [dict(root=r, generation=p["generation"]) for r,p in inventory["pending"].items()])
    result = dict(status="READ_ONLY", receiver_sha256=pin, observed_ns=at, worker_stop="NOT_OBSERVED",
                  resume="NOT_GRANTED", decision="KEEP_LOCAL", refs=refs)
    if op != "inventory":
        view = patrol(inventory, refs)
        if op == "patrol":
            result["findings"] = view
        else:
            expected = inventory_hashes(inventory)
            unresolved = view["unresolved_refs"]
            del inventory, view
            inventory = cold_inventory(trial, at)
            checks = inventory_hashes(inventory)
            require(expected == checks, "different local records after exit")
            result.update(rebuild="MATCH", item_sha256=checks, unresolved_refs=unresolved,
                          disposition="PENDING" if inventory["pending"] or unresolved else "NO_OPEN_LOCAL_WORK")
    trial._read()
    end = time.monotonic_ns()
    require(trial.head == pin and all(row["expired"] == (end >= row["deadline_ns"])
            for row in inventory["jobs"].values()), "receiver changed during inspection")
    return dict(result, inventory=inventory)


def receive_loop(stream):
    """Trusted local test driver. Tokens belong solely to this disposable fixture."""
    with ReceiveTrial() as trial:
        print(json.dumps(dict(scope=RECEIVER_SCOPE, identities=trial.keys, independent_review="NOT_VERIFIED",
                              external_execution="NOT_GRANTED")), flush=True)
        for line in stream:
            try:
                packet = json.loads(line, object_pairs_hook=ds.unique)
                documents.fields(packet, "identity request")
                result = trial.call(packet["identity"], packet["request"])
            except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError):
                result = dict(status="REJECTED_OR_UNKNOWN", next_step="query", external_execution="NOT_GRANTED")
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


def rehearse_receive():
    """Fixed positive and adverse commands, including actual reads after a discarded response."""
    runs, denied = {}, []
    with ReceiveTrial() as trial:
        def send(role, op, **fields):
            return trial.call(trial.keys[role], dict(op=op, **fields))

        def reject(label, role, op, **fields):
            pin = trial.head
            try:
                send(role, op, **fields)
            except ValueError as exc:
                require(trial.head == pin, "rejected operation changed receiver")
                denied.append(dict(case=label, reason=str(exc)))
                return
            raise ValueError("unexpected acceptance: " + label)

        def permit(root, scope="sheet", branch="blue"):
            pin = send("owner", "inspect", scope=scope)
            grant = send("owner", "grant", root=root, worker="worker-a", purpose="preview",
                         environment="fixture", branch=branch, scope=scope, ttl_ms=60000, budget=256,
                         input_sha256=pin["input_sha256"], target_sha256=pin["target_sha256"])
            return dict(root=root, generation=grant["generation"], permit=grant["permit"])

        def prepare(ticket):
            send("sender", "send", **ticket)
            send("worker-a", "claim", **ticket)
            row = send("worker-a", "stage", **ticket, choice="number")
            body = dict(root=ticket["root"], generation=ticket["generation"], sha256=row["candidate_sha256"])
            reject("worker_cannot_admit", "worker-a", "admit", **body)
            send("owner", "admit", **body)
            return dict(ticket, sha256=body["sha256"])

        first = permit("withdrawn")
        blocked = permit("second", "sheet/field", "green")
        reject("different_worker", "worker-b", "claim", **first)
        candidate = prepare(first)
        reject("different_branch_shared_cells", "sender", "send", **blocked)
        runs["revoked_before"] = send("owner", "revoke", root=first["root"], generation=first["generation"])
        reject("late_arrival", "worker-a", "receive", **candidate)
        reject("old_wakeup", "worker-a", "wake", **first)
        require(not send("owner", "inspect", scope="sheet")["visible"], "revoked input landed")
        good = prepare(blocked)
        send("worker-a", "receive", **good)  # Deliberately discard the caller's acknowledgement.
        pin = trial.head
        result = send("owner", "query", root=good["root"])
        duplicate = send("worker-a", "receive", **good)
        require(duplicate["replay"] and result["receipt"] == duplicate["receipt"] and trial.head == pin,
                "receipt replay changed the target")
        runs["recovered"] = result
        runs["visible"] = send("owner", "inspect", scope="sheet")
        require(runs["visible"]["visible"]["field"]["value"] == "number", "missing actual delivery")
        runs["revoked_after"] = send("owner", "revoke", root=good["root"], generation=good["generation"])
        require(runs["revoked_after"]["receipt"] == result["receipt"] and
                not send("owner", "inspect", scope="sheet")["visible"], "invalid post-revocation result")
        lost = permit("unknown")
        late = prepare(lost)
        ref = dict(root=lost["root"], generation=lost["generation"])
        runs["disconnected"] = send("owner", "disconnect", **ref)
        reject("lost_worker", "worker-a", "receive", **late)
        next_ticket = permit("takeover", "sheet/field")
        reject("unresolved_scope", "sender", "send", **next_ticket)
        isolated = prepare(permit("unrelated", "notes"))
        runs["unrelated"] = send("worker-a", "receive", **isolated)
        audit = send("inspector", "probe", **ref)
        runs["resolved"] = send("owner", "resolve", **ref, finding=audit["finding"])
        replacement = prepare(next_ticket)
        runs["takeover"] = send("worker-a", "receive", **replacement)
        require(runs["takeover"]["result"] == "ACCEPTED" and runs["resolved"]["revoked"], "unsafe takeover")
        reject("external_action", "worker-a", "publish", **replacement)
        disk = trial._read()
        require(sum(e["op"] == "receive" for e in disk["audit"]) == 3, "wrong receipt count")
        return dict(schema="devstatus-receive/1", status="MATCH", scope=RECEIVER_SCOPE,
                    runs=runs, rejected=denied, accepted=3, receiver_sha256=trial.head,
                    independent_review="NOT_VERIFIED", release="NOT_GRANTED", external_execution="NOT_GRANTED")


def rehearse_patrol():
    """Seed a private receiver fixture, then compare two read paths at the same receiver head."""
    with ReceiveTrial() as trial:
        def call(role, op, **fields):
            return trial.call(trial.keys[role], dict(op=op, **fields))

        def grant(root, scope, worker, branch):
            pins = call("owner", "inspect", scope=scope)
            row = call("owner", "grant", root=root, scope=scope, worker=worker, branch=branch,
                       environment="fixture", purpose="preview", ttl_ms=60000, budget=256,
                       input_sha256=pins["input_sha256"], target_sha256=pins["target_sha256"])
            return dict(root=root, generation=row["generation"]), row["permit"]

        for root, scope in (("withdrawn", "notes"), ("offline", "sheet")):
            ref, ticket = grant(root, scope, "worker-a", "blue")
            call("sender", "send", **ref, permit=ticket)
            call("worker-a", "claim", **ref, permit=ticket)
            row = call("worker-a", "stage", **ref, permit=ticket, choice="number")
            if root == "withdrawn":
                call("owner", "admit", **ref, sha256=row["candidate_sha256"])
                call("worker-a", "receive", **ref, permit=ticket, sha256=row["candidate_sha256"])
                call("owner", "revoke", **ref)
            else:
                call("owner", "disconnect", **ref)
        waiting, _ = grant("waiting", "sheet/field", "worker-b", "green")
        pin = trial.head
        original = ds.identity((trial.folder / "receiver.json").lstat())
        request = dict(receiver_sha256=pin, refs=[ref, ref, dict(root=waiting["root"], generation=1)])
        limits = dict(calls=1, parallelism=1, actor="inspector", bytes=65536, wall_ms=10000)
        costs = {}

        def measure(op):
            start = time.monotonic_ns()
            result = call("inspector", op, **request)
            size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
            inputs = len(json.dumps(dict(op=op, **request), separators=(",", ":")).encode())
            duration = time.monotonic_ns()-start
            require(trial.head == pin and ds.identity((trial.folder / "receiver.json").lstat()) == original
                    and os.listdir(trial.folder) == ["receiver.json"], "inspection changed the receiver")
            require(size+inputs <= limits["bytes"] and duration <= limits["wall_ms"]*1000000,
                    "read budget exceeded")
            costs[op] = dict(request_bytes=inputs, response_bytes=size, elapsed_ns=duration)
            return result

        local = measure("inventory")
        guided = measure("patrol")
        require(local["inventory"] == guided["inventory"] and local["refs"] == guided["refs"],
                "comparison inputs differ")
        findings = guided["findings"]
        require(findings["disconnected"] == ["offline"] and findings["duplicate_refs"] == [ref] and
                findings["blocked_by"] == {"waiting": ["offline"]} and findings["unresolved_refs"] and
                findings["unlisted_pending"] == ["waiting"], "missed pending work")
        del guided
        rebuilt = measure("exit-check")
        require(rebuilt["inventory"] == local["inventory"] and rebuilt["disposition"] == "PENDING" and
                rebuilt["unresolved_refs"] == findings["unresolved_refs"] and trial.head == pin,
                "unreconciled exit")
        return dict(schema="devstatus-patrol/1", status="READ_ONLY", scope=RECEIVER_SCOPE, receiver_sha256=pin,
                    comparison=dict(equivalent_local_records=True, limits=limits, costs=costs, writes=0,
                                    human_cost="NOT_MEASURED", platform_g4="NOT_RUN", advantage="UNPROVEN"),
                    findings=findings, exit_check=rebuilt, decision="KEEP_LOCAL", external_execution="NOT_GRANTED",
                    independent_review="NOT_VERIFIED", release="NOT_GRANTED")


def main():
    try:
        args = sys.argv[1:]
        if args == ["--patrol"]:
            print(json.dumps(rehearse_patrol(), ensure_ascii=False, indent=2))
            return 0
        if args == ["--receive-loop"]:
            receive_loop(sys.stdin)
            return 0
        if args == ["--receive"]:
            print(json.dumps(rehearse_receive(), ensure_ascii=False, indent=2))
            return 0
        if args[:1] == ["--startup"]:
            require(len(args) in (1, 2), "usage: project-rehearse --startup [RUNTIME_SHA256]")
            print(json.dumps(rehearse_startup(args[1] if len(args) == 2 else None), ensure_ascii=False, indent=2))
            return 0
        require(len(args) == 2 or (len(args) == 3 and args[-1] == "--text"),
                "usage: project-rehearse PROJECT CHANGE [--text]")
        result = rehearse(ds.BASE / "portfolio.json", *args[:2])
        if len(args) == 3:
            print(f"{args[0]} · {args[1]}  Restored {result['reproduction']}  "
                  f"Strict check {result['strict']}  Decision {result['decision']}")
            print(f"Compared {len(result['files'])} files by content and mode. Temporary directory removed.")
            print(f"Restored state digest  {result['restored_sha256']}")
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        if sys.argv[1:2] == ["--patrol"]:
            print(json.dumps(dict(schema="devstatus-patrol/1", status="UNCONFIRMED", decision="STOP",
                                  worker_stop="NOT_OBSERVED", disposition="UNKNOWN", external_execution="NOT_GRANTED")))
            return 2
        if sys.argv[1:2] in (["--receive"], ["--receive-loop"]):
            print(json.dumps(dict(schema="devstatus-receive/1", status="UNCONFIRMED",
                                  release="NOT_GRANTED", external_execution="NOT_GRANTED")))
            return 2
        if sys.argv[1:2] == ["--startup"]:
            print(json.dumps(dict(schema="devstatus-startup-rehearsal/1", status="UNCONFIRMED",
                                  release="UNKNOWN", execution="NOT_GRANTED",
                                  error=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)))
            return 2
        print(json.dumps(dict(schema=SCHEMA, reproduction="UNCONFIRMED", error=str(exc) or type(exc).__name__)))
        return 2
