"""DevStatus v1. Read the single host-bound change, print JSON, do nothing else."""
import datetime as dt
from contextlib import contextmanager
from collections import OrderedDict
from contextvars import ContextVar
from threading import Lock
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import unicodedata

BASE = Path(__file__).resolve().parent
SCHEMA = "devstatus/1"
ORIGIN = "https://github.com/KZDWang/ProjectManagement.git"
# Bypass the macOS xcrun launcher and its cache when Command Line Tools are installed.
CLT_GIT = Path("/Library/Developer/CommandLineTools/usr/bin/git")
GIT = CLT_GIT if CLT_GIT.is_file() else "/usr/bin/git"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON key")
    return result


def identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_ctime_ns, info.st_mtime_ns)


@contextmanager
def directory_fd(path):
    """Anchor every component at BASE. Reuse only while the directory is held."""
    require((path == BASE or BASE in path.parents) and ".." not in path.parts, "outside product")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(BASE, flags)
    try:
        for part in path.relative_to(BASE).parts:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def reader(path, guard=None, *, parent_fd=None):
    """Open only the checked file. A supplied fd must be the anchored parent."""
    require(BASE in path.parents and ".." not in path.parts and path.name, "outside product")
    if guard:
        guard(path)
    try:
        if parent_fd is None:
            with directory_fd(path.parent) as directory:
                with _read_at(directory, path) as pair:
                    yield pair
        else:
            require(os.path.samestat(os.fstat(parent_fd), path.parent.lstat()), "directory changed")
            with _read_at(parent_fd, path) as pair:
                yield pair
    except PermissionError as exc:
        raise PermissionError(exc.errno, "cannot read input", str(path.relative_to(BASE))) from exc


@contextmanager
def _read_at(directory, path):
    flags = os.O_RDONLY | os.O_NOFOLLOW
    info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode), "linked or unsupported input")
    require(info.st_nlink == 1, "linked input")
    fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        require(identity(os.fstat(fd)) == identity(info), "input replaced before read")
        yield stream, info
        try:
            after = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            require(identity(after) == identity(path.lstat()), "input path changed while reading")
        except FileNotFoundError as exc:
            raise ValueError("input disappeared while reading") from exc
        require(identity(os.fstat(fd)) == identity(info) == identity(after),
                "input changed while reading")


def load(path, *, guard=None):
    with reader(path, guard) as (stream, _):
        raw = stream.read()
    value = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(value, dict), "expected JSON object")
    return value, hashlib.sha256(raw).hexdigest()


def digest(obj):
    data = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def local_path(path, *, metadata=False):
    """Reject escapes lexically, before inspecting any candidate outside the product."""
    require((path == BASE or BASE in path.parents) and ".." not in path.parts, "outside product")
    current = BASE
    for part in path.relative_to(BASE).parts:
        require(metadata or part.casefold() != ".git", "Git metadata is private")
        current /= part
        require(not current.is_symlink(), "linked path")
    return path


def location(name):
    relative = Path(text(name))
    require(not relative.is_absolute() and str(relative) == name, "expected product-relative path")
    return local_path(BASE / relative)


def check_git_tree(dot, guard=None):
    """Preflight local metadata before Git can interpret it. Never follow links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(path, fd):
        try:
            for name in os.listdir(fd):
                child = path / name
                if guard:
                    guard(child)
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    walk(child, os.open(name, flags, dir_fd=fd))
                else:
                    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                            "linked or special Git metadata")
        finally:
            os.close(fd)

    if guard:
        guard(dot)
    walk(dot, os.open(dot, flags))
    for name in ("commondir", "gitdir", "worktrees", "objects/info/alternates",
                 "objects/info/http-alternates", "config.worktree", "info/grafts", "shallow"):
        require(not os.path.lexists(dot / name), "shared or redirected Git metadata")
    replacements = dot / "refs/replace"
    require(not replacements.exists() or not any(replacements.iterdir()), "replacement refs")
    packed = dot / "packed-refs"
    if packed.exists():
        with packed.open("rb") as stream:
            require(not any(b" refs/replace/" in line for line in stream), "replacement refs")


def independent_repo(root, guard):
    """Only this checkout and self-contained, remote-free local fixtures are eligible."""
    dot = local_path(root / ".git", metadata=True)
    require(dot.is_dir(), "outside project or missing independent Git directory")
    check_git_tree(dot, guard)
    # Read the local file without following include directives or discovering a parent repo.
    config = subprocess.check_output(
        [GIT, "config", "--no-includes", "--file", str(dot / "config"), "-z", "--list"],
        cwd=root, env=read_env(), stderr=subprocess.DEVNULL, timeout=10)
    for row in config.split(b"\0")[:-1]:
        key, _, value = row.partition(b"\n")
        key = key.lower()
        require(not key.startswith((b"include.", b"includeif.", b"url.", b"submodule."))
                and key not in (b"core.worktree", b"core.excludesfile", b"core.attributesfile"),
                "external Git configuration")
        if key.startswith(b"remote.") and key != b"remote.pushdefault":
            require(root == BASE and key.startswith(b"remote.origin."), "foreign Git remote")
            if key in (b"remote.origin.url", b"remote.origin.pushurl"):
                require(value == ORIGIN.encode(), "foreign Git remote")


def read_env():
    return {"PATH": f"{Path(GIT).parent}:/usr/bin:/bin", "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": "/dev/null"}


def git(root, *args, missing=False):
    local_path(root)
    cmd = [GIT, "--no-replace-objects", "--no-optional-locks", "-c", "core.fsmonitor=false",
           "-c", "core.hooksPath=/dev/null", "-C", str(root), *args]
    r = subprocess.run(cmd, env=read_env(), capture_output=True, stdin=subprocess.DEVNULL, timeout=20)
    if missing and r.returncode == 1:
        return None
    if b"Permission denied" in r.stderr or b"Operation not permitted" in r.stderr:
        raise PermissionError(f"git {args[0]} permission denied in {root.relative_to(BASE)}")
    require(r.returncode == 0, f"git {args[0]} failed in {root.relative_to(BASE)}")
    return r.stdout


# One inventory per collection, never shared between concurrent queries.
_COLLECTION = ContextVar("collection", default=None)


class Collection:
    def __init__(self, guard):
        self.guard = guard
        self.scan_id = object()
        self.scans = {}
        self.observed = {}
        self.recheck = False

    def restart(self, missing_evidence):
        self.scans.clear()
        self.recheck = missing_evidence


@contextmanager
def collection(guard):
    batch = Collection(guard)
    token = _COLLECTION.set(batch)
    try:
        yield batch
    finally:
        _COLLECTION.reset(token)


class ByteCache:
    """Process-local. A hit requires the actual guarded bytes, even on a clean stat."""
    def __init__(self, budget):
        self.budget = budget
        self.size = 0
        self.rows = OrderedDict()
        self.lock = Lock()

    def hashes(self, path, data, fmt, scan_id):
        key = path, fmt
        with self.lock:
            old = self.rows.get(key)
            if old and old[0] == data:
                self.rows[key] = (old[0], old[1], scan_id)
                self.rows.move_to_end(key)
                return old[1]
        result = content_hashes(data, fmt)
        with self.lock:
            old = self.rows.pop(key, None)
            if old:
                self.size -= len(old[0])
            # A sequential scan larger than the cache would evict its entire
            # working set on every pass. Admit at most one cacheful per query.
            while self.rows and (self.size + len(data) > self.budget or len(self.rows) >= 32768):
                if next(iter(self.rows.values()))[2] is scan_id:
                    return result
                self.size -= len(self.rows.popitem(last=False)[1][0])
            if len(data) <= self.budget:
                self.rows[key] = (data, result, scan_id)
                self.size += len(data)
        return result


def content_hashes(data, fmt):
    blob = hashlib.new(fmt, f"blob {len(data)}\0".encode())
    blob.update(data)
    return hashlib.sha256(data).hexdigest(), blob.hexdigest()


_BYTES = ByteCache(32 * 1024 * 1024)


def fingerprint(root, name, *, guard=None, blob_format=None):
    p = root / name
    require(root in p.parents, "invalid input path")
    try:
        with reader(p, guard) as (stream, info):
            batch = _COLLECTION.get()
            if batch is not None and guard == batch.guard and blob_format:
                # Only the second fence of an evidence-free, blocked query.
                # No identity-only hits across requests or on a strict check.
                stamp = identity(info), blob_format
                prior = batch.observed.get(p)
                if (batch.recheck and prior and prior[0] == stamp
                        and info.st_ctime_ns % 1000000000 and info.st_mtime_ns % 1000000000):
                    return list(prior[1])
                if info.st_size <= 1048576:
                    data = stream.read()
                    require(len(data) == info.st_size, "short input read")
                    hashes = _BYTES.hashes(p, data, blob_format, batch.scan_id)
                else:
                    hashes = stream_hashes(stream, info, blob_format)
                row = [name, stat.S_IMODE(info.st_mode), *hashes]
                batch.observed[p] = stamp, tuple(row)
                return row
            return [name, stat.S_IMODE(info.st_mode), *stream_hashes(stream, info, blob_format)]
    except FileNotFoundError:
        return [name, "absent"]


def stream_hashes(stream, info, blob_format):
    sha = hashlib.sha256()
    if blob_format:
        blob = hashlib.new(blob_format, f"blob {info.st_size}\0".encode())
    for chunk in iter(lambda: stream.read(131072), b""):
        sha.update(chunk)
        if blob_format:
            blob.update(chunk)
    return [sha.hexdigest(), blob.hexdigest()] if blob_format else [sha.hexdigest()]


def snapshot(repo_id, config, scope=None, *, guard=None, inventory=None):
    """Read each file once. A scoped view filters the very same index and bytes."""
    require(set(config) == {"root"}, "repository must declare only its root")
    root = location(text(config["root"]))
    batch = _COLLECTION.get()
    if batch is not None and guard == batch.guard:
        batch = batch.scans
        key = root, repo_id, digest(scope)
        if key not in batch:
            entries = {}
            detail = scan_files(repo_id, root, scope, guard, entries)
            batch[key] = detail, entries
        detail, entries = batch[key]
        if inventory is not None:
            inventory.update(entries)
        return dict(detail)
    return scan_files(repo_id, root, scope, guard, inventory)


def scan_files(repo_id, root, scope, guard, inventory):
    independent_repo(root, guard)
    require(git(root, "rev-parse", "--show-toplevel") == os.fsencode(root) + b"\n",
            "configured directory is not the repository root")
    head = git(root, "rev-parse", "--verify", "--quiet", "HEAD", missing=True)
    if head is None:
        git(root, "symbolic-ref", "--quiet", "HEAD")
    head = head.strip().decode() if head else None
    index = {}
    for record in git(root, "ls-files", "--stage", "-z").split(b"\0")[:-1]:
        entry, path = record.split(b"\t", 1)
        mode, _, stage = entry.split()
        require(stage == b"0" and mode in (b"100644", b"100755"),
                "unmerged index, symlink or submodule unsupported")
        index[os.fsdecode(path)] = entry.decode("ascii")
    others = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    new = {os.fsdecode(path) for path in others.split(b"\0")[:-1]}
    require(not new.intersection(index), "index changed while scanning")
    # Include staged content separately, even when the worktree was restored to HEAD.
    files = {}
    blob_format = None
    if inventory is not None:
        blob_format = git(root, "rev-parse", "--show-object-format").strip().decode()
        require(blob_format in ("sha1", "sha256"), "unsupported Git object format")
    names = sorted(set(index) | new)
    if guard:
        for name in names:
            guard(root / name)
    for name in names:
        row = fingerprint(root, name, guard=guard, blob_format=blob_format)
        require(name not in new or row[1] != "absent", "untracked input vanished")
        if inventory is not None:
            # Reuse the very same bytes for Git comparisons without changing v1 digests.
            blob = row.pop() if row[1] != "absent" else None
            inventory[name] = (index.get(name), blob, *row[1:])
        files[name] = [index.get(name), *row[1:]]

    return snapshot_detail(repo_id, root, head, files, scope)


def snapshot_detail(repo_id, root, head, files, scope):
    """Evaluate an already acquired inventory without a second access to the source."""
    new = {name for name, row in files.items() if row[0] is None}
    detail = {"id": repo_id, "root": str(root), "head_sha": head,
              "worktree_digest": digest(files), "tracked": len(files) - len(new),
              "untracked_included": len(new), "task_digest": None}
    if scope is not None:
        require(isinstance(scope, list) and scope and len(set(scope)) == len(scope),
                "empty or duplicate task scope")
        selected = set()
        for rule in scope:
            path = Path(text(rule))
            require(path.parts and not path.is_absolute() and ".." not in path.parts
                    and rule in (path.as_posix(), path.as_posix() + "/"), "invalid task path")
            matches = {n for n in files if n.startswith(rule)} if rule.endswith("/") else {rule}
            require(any(n in files and files[n][1] != "absent" for n in matches),
                    f"missing required task input: {rule}")
            selected.update(matches)
        detail.update(task_scope=sorted(scope),
                      task_digest=digest([sorted(scope), {n: files[n] for n in selected}]),
                      task_files=len(selected), task_untracked=len(selected & new))
    return detail


def workspace(binding, repos):
    def key(scope, field):
        rows = [[r["id"], r["head_sha"], r[field]] for r in repos]
        return digest(["worktree/2", binding, scope, rows])

    scoped = all(r["task_digest"] is not None for r in repos)
    total = sum(r["tracked"] + r["untracked_included"] for r in repos)
    untracked = sum(r["untracked_included"] for r in repos)
    task_files = sum(r["task_files"] for r in repos) if scoped else None
    task_new = sum(r["task_untracked"] for r in repos) if scoped else None
    coverage = {"workspace": "FULL", "files": total, "untracked": untracked,
                "task": ("FULL" if task_files == total else "PARTIAL") if scoped else "UNSCOPED",
                "task_files": task_files, "task_untracked": task_new,
                "unattributed_untracked": untracked - task_new if scoped else None,
                "has_unattributed_untracked": untracked > task_new if scoped else None}
    return {"input_sha256": key("workspace", "worktree_digest"),
            "task_input_sha256": key("task", "task_digest") if scoped else None,
            "coverage": coverage, "repositories": repos}


def visible_text(value):
    return isinstance(value, str) and any(
        not c.isspace() and unicodedata.category(c) not in ("Cf", "Cc", "Mn", "Me")
        and c not in "\u115f\u1160\u2800\u3164\uffa0" for c in value)


def text(value):
    require(visible_text(value), "expected nonempty text")
    return value


def sha(value):
    require(re.fullmatch("[0-9a-f]{64}", text(value)), "expected SHA-256")
    return value


def moment(value):
    """Compare zoned whole seconds and exact fractional digits, even on Python 3.9."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?"
                         r"(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", text(value), re.ASCII)
    require(match, "expected timestamp with time zone")
    whole, digits, zone = match.groups()
    instant = dt.datetime.fromisoformat(whole + zone.replace("Z", "+00:00"))
    # Trailing zeros are insignificant. Lexical order now matches fractional order.
    key = (instant, (digits or "").rstrip("0"))
    now = dt.datetime.now(dt.timezone.utc)
    require(key <= (now.replace(microsecond=0), f"{now.microsecond:06d}".rstrip("0")),
            "timestamp cannot be in the future")
    return key


def timestamp(value):
    moment(value)
    return value


def ambiguous_display(value):
    # Explicit bidi overrides/isolates can reorder even otherwise legible evidence.
    return any(c in "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
               for c in value)


def display(value):
    """Escape untrusted data within a single human-readable output line."""
    return "".join(ascii(c)[1:-1] if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")
                   or c in "\u115f\u1160\u2800\u3164\uffa0"
                   else c for c in value)


def relative_status(result, root):
    result["source"]["path"] = str(Path(result["source"]["path"]).relative_to(root))
    for repo in result["workspace"]["repositories"]:
        repo["root"] = str(Path(repo["root"]).relative_to(root))
    return result


def observations(path, binding, target, current, *, guard=None):
    try:
        record, revision = load(path, guard=guard)
    except FileNotFoundError:
        record, revision = None, None

    def evidence_bytes(ref):
        original = path.parent / ref
        require(original != path, "circular evidence")
        if guard:
            guard(original)
        local_path(original)
        info = original.lstat()
        require(info.st_nlink == 1 and stat.S_ISREG(info.st_mode)
                and not os.path.samestat(path.lstat(), info), "invalid evidence file")
        with reader(original, guard) as (stream, _):
            return stream.read()

    return assess(path, binding, target, current, record, revision, evidence_bytes)


def assess(path, binding, target, current, record, revision, evidence_bytes):
    result = {"source": {"path": str(path), "sha256": None},
              "verification": {"verdict": "MISSING", "applicability": "UNKNOWN"},
              "decision": {"state": "UNKNOWN"},
              "runtime": {"target": target, "live": "UNKNOWN", "last_observation": None}}
    if record is None:
        return result
    require(all(record[k] == v for k, v in binding.items()), "record scope mismatch")
    require(set(record) <= {"project", "change", "verification", "decision", "runtime"},
            "unknown record type")
    result["source"]["sha256"] = revision
    if "runtime" in record:
        require(isinstance(record["runtime"], dict) and record["runtime"].get("target") == target,
                "runtime target mismatch")

    def bound(row, fields):
        shared = {"scope", "input_sha256", "evidence", "evidence_sha256"}
        require(isinstance(row, dict) and set(row) == fields | shared, "invalid receipt fields")
        scope = row["scope"]
        require(scope in ("workspace", "task"), "invalid receipt scope")
        expected = current["task_input_sha256" if scope == "task" else "input_sha256"]
        require(expected is not None, "task fingerprint unavailable")
        value = "MATCH" if sha(row["input_sha256"]) == expected else "STALE"
        ref = Path(text(row["evidence"]))
        require(ref.parts and not ref.is_absolute() and ".." not in ref.parts
                and ref.as_posix() == row["evidence"], "invalid evidence path")
        require(ref.name != Path(path).name or len(ref.parts) != 1, "circular evidence")
        want = sha(row["evidence_sha256"])
        status = "MISSING"
        try:
            raw = evidence_bytes(ref)
        except FileNotFoundError:
            pass
        else:
            if hashlib.sha256(raw).hexdigest() != want:
                status = "MISMATCH"
            else:
                status = "MATCH" if visible_text(raw.decode("utf-8", errors="replace")) else "EMPTY"
        if status != "MATCH":
            value = "UNKNOWN"
        return {**row, "evidence_status": status, "applicability": value}

    if "verification" in record:
        v = bound(record["verification"], {"verdict", "suite", "tested_at", "end_input_sha256"})
        require(v["verdict"] in ("PASS", "FAIL"), "invalid verification verdict")
        text(v["suite"])
        timestamp(v["tested_at"])
        if sha(v["end_input_sha256"]) != v["input_sha256"]:
            v["applicability"] = "UNSTABLE"
        result["verification"] = v
    if "decision" in record:
        d = record["decision"]
        require(isinstance(d, dict) and set(d) == {"state", "id", "decided_at"}
                and d["state"] in ("PAUSED", "RESUMED"), "invalid decision")
        result["decision"] = {"state": d["state"], "id": text(d["id"]),
                              "decided_at": timestamp(d["decided_at"])}
    if "runtime" in record:
        r = bound(record["runtime"], {"target", "build_sha256", "observed_at"})
        timestamp(r["observed_at"])
        sha(r["build_sha256"])
        result["runtime"]["last_observation"] = r
    return result


def status():
    require(len(sys.argv) == 1, "status is bound by host, no arguments")
    binding_name = "binding.json"
    binding, binding_sha = load(location(binding_name))
    require(set(binding) == {"project", "change"}, "invalid binding")
    projects, registry_sha = load(location("projects.json"))
    require(set(projects) == {binding["project"]}, "foreign project registration")
    project = projects[text(binding["project"])]
    change = project["changes"][text(binding["change"])]
    require(set(change) <= {"requires", "records", "target", "scope"}, "unknown change settings")
    if (BASE / ".git").exists() or (BASE / ".git").is_symlink():
        require(binding == {"project": "devstatus", "change": "DS-01"}
                and project["repositories"] == {"tool": {"root": "."}}
                and change["records"] == ".local/DS-01.json", "product binding changed")
    required = change["requires"]
    require(isinstance(required, list) and required and len(set(required)) == len(required),
            "empty or duplicate membership")
    scopes = change.get("scope", {})
    require(isinstance(scopes, dict) and ("scope" not in change or set(scopes) == set(required))
            and all(isinstance(paths, list) for paths in scopes.values()),
            "task scope must cover exactly the required repositories")

    def scan():
        return [snapshot(text(k), project["repositories"][k], scopes.get(k)) for k in sorted(required)]

    repos = scan()
    require(len(set(r["root"] for r in repos)) == len(repos), "duplicate repository root")
    view = workspace(binding, repos)
    records = observations(location(change["records"]), binding, text(change["target"]), view)
    require(repos == scan(), "workspace changed during query")
    require(records == observations(location(change["records"]), binding, change["target"], view),
            "records changed during query")
    require(load(location(binding_name))[1] == binding_sha and
            load(location("projects.json"))[1] == registry_sha, "configuration changed during query")
    return relative_status({"schema": SCHEMA, **binding, "registry_sha256": registry_sha,
                            "workspace": view, **records}, BASE)


def main():
    try:
        print(json.dumps(status(), indent=2, ensure_ascii=False))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(json.dumps({"schema": SCHEMA, "error": str(e) or type(e).__name__}))
        sys.exit(2)
