"""Collect explicit base -> HEAD -> index -> working file transitions."""
from collections import defaultdict
import os
import re
import stat

import devstatus as ds
from devstatus import require
from portfolio import relative


def tree(root, commit, guard):
    if commit is None:
        return {}
    require(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ds.text(commit)),
            "expected full baseline commit")
    require(ds.git(root, "cat-file", "-t", commit).strip() == b"commit", "invalid baseline")
    rows = {}
    for entry in ds.git(root, "ls-tree", "-rz", commit).split(b"\0")[:-1]:
        info, name = entry.split(b"\t", 1)
        mode, kind, oid = info.decode("ascii").split()
        require(kind == "blob" and mode in ("100644", "100755"), "unsupported Git object")
        path = os.fsdecode(name)
        guard(root / relative(path))
        rows[path] = (mode, oid)
    return rows


def diff(repo, base, head, files):
    """Report each layer independently, including a restored worktree over a dirty index."""
    index, disk = {}, {}
    for path, (entry, blob, mode, *_) in files.items():
        if entry:
            chmod, oid, _stage = entry.split()
            index[path] = (chmod, oid)
        if blob:
            disk[path] = ("100755" if mode & 0o100 else "100644", blob)
    changes = {}
    for layer, left, right in (("committed", base, head), ("staged", head, index),
                               ("worktree", index, disk)):
        adds, deletes = defaultdict(list), defaultdict(list)
        for name in sorted(left.keys() | right.keys()):
            old, new = left.get(name), right.get(name)
            if old == new:
                continue
            change = changes.setdefault(name, {"repo": repo, "path": name, "layers": {}})
            if not old:
                kind = "UNTRACKED" if layer == "worktree" else "ADDED"
                adds[new[1]].append(name)
            elif not new:
                kind = "DELETED"
                deletes[old[1]].append(name)
            else:
                kind = "MODE" if old[1] == new[1] else "MODIFIED"
            change["layers"][layer] = {"kind": kind, "before": old, "after": new}
        for oid in sorted(adds.keys() & deletes.keys()):
            if len(adds[oid]) == len(deletes[oid]) == 1:
                a, b = deletes[oid][0], adds[oid][0]
                changes[a]["layers"][layer]["same_blob_added"] = b
                changes[b]["layers"][layer]["same_blob_deleted"] = a
    for name in sorted(changes):
        yield {**changes[name], "working": list(files[name][2:]) if name in files else ["absent"]}


def collect(selection, baselines):
    require(isinstance(baselines, dict) and baselines.keys() == selection.repos.keys(),
            "baseline membership mismatch")
    repos, changes, visible, snapshots = {}, [], set(), []
    index, permissions = {}, []
    for key, root in selection.repos.items():
        files = {}
        snap = ds.snapshot(key, {"root": str(root.relative_to(ds.BASE))},
                           selection.scopes.get(key), guard=selection.input_guard, inventory=files)
        for name, (entry, blob, mode, *_) in files.items():
            if entry:
                index[key, name] = entry.split()[1]
            if blob and mode not in (0o644, 0o755):
                # Git stores only the executable bit. No previous POSIX mode is inferred.
                permissions.append(dict(repo=key, path=name, mode=oct(mode)))
        snapshots.append(snap)
        head = snap["head_sha"]
        current = tree(root, head, selection.input_guard)
        before = current if baselines[key] == head else tree(root, baselines[key], selection.input_guard)
        if baselines[key] is not None and baselines[key] != head:
            require(head and ds.git(root, "merge-base", "--is-ancestor", baselines[key], head,
                                    missing=True) is not None, "baseline is not an ancestor of HEAD")
        for change in diff(key, before, current, files):
            # A staged deletion can hide a newly ignored replacement from both Git lists.
            # Check metadata only. Content requires an explicit dependency declaration.
            if change["path"] not in files:
                path = root / change["path"]
                selection.dependency_guard(path)
                try:
                    info = path.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    pass
                else:
                    if stat.S_ISREG(info.st_mode):
                        require(info.st_nlink == 1, "linked replacement")
                        change["working"] = ["ignored"]
                    elif stat.S_ISDIR(info.st_mode):
                        # An ordinary file-to-directory transition has visible descendants.
                        if not any(p.startswith(change["path"] + "/") for p in files):
                            change["working"] = ["ignored_dir"]
                    else:
                        raise ValueError("unsupported replacement: " + change["path"])
            changes.append(change)
        visible.update((key, path) for path, f in files.items() if f[1] is not None)
        repos[key] = {"root": str(root.relative_to(selection.boundary.root)),
                      "baseline": baselines[key], "head": head, "digest": snap["worktree_digest"]}
    paths = {key: row["root"] for key, row in repos.items()}
    scope = {**selection.binding, "target": selection.target, "paths": paths}
    observations = ds.observations(selection.record, selection.binding, selection.target,
                                   ds.workspace(scope, snapshots), guard=selection.boundary.receipt_file)
    observations["source"]["path"] = str(selection.record.relative_to(selection.boundary.root))
    return repos, changes, visible, observations, index, permissions
