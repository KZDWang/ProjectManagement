"""Read decision evidence and original documents for one registered synthetic task."""
from collections import defaultdict
from pathlib import Path
import datetime as dt
import os
import re
import secrets
import hashlib
import json

import devstatus as ds
import materials
import portfolio
from devstatus import require, moment
from portfolio import identifier

SCHEMA = "devstatus-documents/1"


def fields(row, keys):
    require(isinstance(row, dict) and set(row) == set(keys.split()), "invalid fields: " + keys)


def unique(rows, key):
    require(isinstance(rows, list), "expected list of records")
    result = {}
    seen = set()
    for row in rows:
        name = identifier(row[key])
        identity = portfolio.canonical(name)
        require(identity not in seen, f"duplicate {key}: {name}")
        seen.add(identity)
        result[name] = row
    return result


def check_paths(catalog):
    """Reserve every role before opening any evidence, even for a partial query."""
    paths = {Path("catalog.json"), Path("b-prefix.json")}
    parents = set()

    def reserve(raw):
        path = portfolio.canonical(portfolio.relative(raw))
        require(path not in parents and path not in paths and paths.isdisjoint(path.parents),
                "duplicate or overlapping source, retention or destination")
        paths.add(path)
        parents.update(path.parents)

    for group in ("revisions", "decisions", "trials"):
        require(isinstance(catalog[group], list), "invalid " + group)
        for item in catalog[group]:
            if group == "trials":
                reserve(item["destination"])
                reserve(item["entry"]["path"])
                if item["retention"] is not None:
                    reserve(item["retention"]["path"])
            else:
                reserve(item["source"]["path"])


def check_chain(items, link, group):
    """Every edge stays in one lineage and ends at a root, independent of file order."""
    done = set()
    for key in items:
        visited = set()
        while key is not None and key not in done:
            require(key not in visited, f"cycle at {key}")
            visited.add(key)
            parent = items[key][link]
            if parent is not None:
                require(parent in items and group(items[parent]) == group(items[key]),
                        f"broken {link} at {key}")
            key = parent
        done.update(visited)


class Originals:
    def __init__(self, selection):
        self.scope = {**selection.binding, "target": selection.target}
        self.folder = selection.boundary.local("documents/" + selection.binding["change"])
        self.guard = selection.boundary.receipt_file
        self.base_required = selection.required_decisions
        self.required_decisions = self.base_required
        self.ledger = []
        self.head = selection.boundary.local("checks/" + selection.binding["change"] + "/b-required.json")
        self.witness = self.folder / "b-prefix.json"
        self.as_of = self.known_at = business_time(dt.datetime.now(dt.timezone.utc).isoformat())

    def verified_bytes(self, reference):
        fields(reference, "path sha256")
        path = self.folder / portfolio.relative(reference["path"])
        self.guard(path)
        expected = ds.sha(reference["sha256"])
        try:
            with ds.reader(path, self.guard) as (stream, _):
                raw = stream.read()
        except FileNotFoundError:
            return None, "MISSING"
        if hashlib.sha256(raw).hexdigest() != expected:
            return None, "MISMATCH"
        return (raw, "MATCH") if raw else (None, "EMPTY")

    def read(self, reference, *, structured=False):
        raw, state = self.verified_bytes(reference)
        if raw is None:
            return None, state
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, "INVALID_UTF8"
        visible = ds.visible_text(body)
        if not visible:
            return None, "EMPTY"
        if not structured and ds.ambiguous_display(body):
            return None, "MANUAL_REVIEW"
        return body, "MATCH"

    def proof(self, reference):
        raw, state = self.read(reference, structured=True)
        if raw is None:
            return None, state
        proof = json.loads(raw, object_pairs_hook=ds.unique)
        require(isinstance(proof, dict) and proof["scope"] == self.scope, "wrong evidence scope")
        if proof.get("kind") == "RETAIN":
            for field in ("by", "quote"):
                if not ds.visible_text(proof[field]) or ds.ambiguous_display(proof[field]):
                    return None, "MANUAL_REVIEW"
        moment(proof["at"])
        return proof, state

    def catalog(self):
        self.required_decisions = self.base_required
        self.ledger, self.extra_files = [], {}
        try:
            row, sha = ds.load(self.folder / "catalog.json", guard=self.guard)
        except FileNotFoundError:
            row, sha = None, None
        self.base_digest = sha
        if row is not None:
            fields(row, "schema scope revisions decisions trials")
            require(row["schema"] == "catalog/1" and row["scope"] == self.scope, "wrong catalog scope")
            check_paths(row)
        try:
            head, head_sha = ds.load(self.head, guard=self.guard)
        except FileNotFoundError:
            self.guard(self.witness)
            require(not self.witness.exists(), "missing required decision manifest")
            return row, sha
        fields(head, "schema scope base_sha256 required entries")
        require(head["schema"] == "b-manifest/1" and head["scope"] == self.scope
                and head["base_sha256"] == sha and ds.digest(head) == head_sha,
                "unconfirmed B manifest or base")
        self.extra_files[self.head] = head_sha
        self.ledger = head["entries"]
        require(isinstance(self.ledger, list) and self.ledger, "empty decision manifest")
        try:
            pin, pin_sha = ds.load(self.witness, guard=self.guard)
        except FileNotFoundError:
            # A newly published first revision may have lost its acknowledgement.
            require(len(self.ledger) == 1, "missing decision checkpoint")
        else:
            n = pin["count"]
            require(type(n) is int and 0 < n <= len(self.ledger)
                    and pin["sha256"] == ds.digest(self.ledger[:n]), "decision manifest replaced")
            self.extra_files[self.witness] = pin_sha
        row = row or dict(schema="catalog/1", scope=self.scope, revisions=[], decisions=[], trials=[])
        required = {k: list(v) for k, v in self.required_decisions.items()}
        for entry in self.ledger:
            fields(entry, "decision revision approval_sha256 effective_at until registered_at authority")
            require(entry["authority"] == "SYNTHETIC_B_APPROVAL", "invalid B authority")
            ds.timestamp(entry["registered_at"])
            ds.sha(entry["approval_sha256"])
            ref, revision = entry["decision"], entry["revision"]
            require(ref["purpose"] == revision["purpose"], "wrong decision purpose")
            required.setdefault(ref["purpose"], []).append(identifier(ref["id"]))
            row["decisions"].append(ref)
            row["revisions"].append(revision)
        require(required == head["required"], "incomplete decision inventory")
        self.required_decisions = required
        check_paths(row)
        return row, ds.digest([sha, head_sha])

    def unregistered(self):
        """Inspect names only in the reserved namespace. Never read orphan contents."""
        root = self.folder / "adoptions"
        self.guard(root)
        if not root.exists():
            return []
        expected = {Path(e[k]["source"]["path"]).relative_to("adoptions")
                    for e in self.ledger for k in ("decision", "revision")}
        names = set()
        for child in root.iterdir():
            self.guard(child)
            if child.is_dir() and child.name in {p.parts[0] for p in expected}:
                names.update(p.relative_to(root) for p in child.iterdir())
            else:
                names.add(child.relative_to(root))
        return sorted(str(Path("adoptions") / p) for p in names - expected)


def business_time(raw):
    # Match ds.moment's precision but allow a future effective date.
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?"
                         r"(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", ds.text(raw), re.ASCII)
    require(match, "expected timestamp with time zone")
    whole, digits, zone = match.groups()
    return dt.datetime.fromisoformat(whole + zone.replace("Z", "+00:00")), (digits or "").rstrip("0")


def publish(selection, approval, recheck, replace):
    """One replace publishes both originals, their lineage and independent inventory."""
    reader = Originals(selection)
    catalog, _ = reader.catalog()
    optional = {"effective_at", "until"}
    required = set("scope actor authority by id purpose track version body quote reason supersedes".split())
    require(isinstance(approval, dict) and required <= approval.keys() <= required | optional,
            "missing or unexpected approval fields")
    require(approval["scope"] == reader.scope and approval["actor"] == "owner" and
            approval["authority"] == "SYNTHETIC_B_APPROVAL", "explicit local B approval required")
    require(selection.boundary.root not in selection.repos.values(), "separate records required")
    for field in ("by", "body", "quote", "reason"):
        require(not ds.ambiguous_display(ds.text(approval[field])), "ambiguous approval text")
    name = identifier(approval["purpose"])
    require(approval["track"] in ("demo", "main") and not name.casefold().startswith("demo."),
            "invalid decision track")
    purpose = ("demo." if approval["track"] == "demo" else "") + name
    key, version = identifier(approval["id"]), identifier(approval["version"])
    if catalog is None:
        require(not selection.required_decisions, "missing registered catalog")
    else:
        require(all(portfolio.canonical(r["id"]) != portfolio.canonical(key)
                    for r in catalog["decisions"]), "decision ID reused")
        for row in catalog["revisions"]:
            if portfolio.canonical(row["purpose"]) == portfolio.canonical(purpose):
                require(row["purpose"] == purpose and
                        portfolio.canonical(row["version"]) != portfolio.canonical(version),
                        "ambiguous purpose or duplicate version")
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    effective, until = approval.get("effective_at", now), approval.get("until")
    start = business_time(effective)
    if until is not None:
        require(start < business_time(until), "invalid approval interval")
    prior = inspect(selection)["purposes"].get(purpose)
    previous, parent, document = None, None, purpose
    if prior:
        require(not prior["issues"] and prior["status"] in ("CURRENT", "NO_DECISION"),
                "decision conflict or missing originals")
        # The current view is time-filtered. A scheduled successor has already
        # consumed its predecessor, including before the first decision takes effect.
        adopted = {d["id"]: d for d in prior["decisions"]
                   if d.get("reported_kind", d["kind"]) == "ADOPT"}
        if adopted:
            check_chain(adopted, "supersedes", lambda d: d["purpose"])
            tips = set(adopted) - {d["supersedes"] for d in adopted.values()}
            require(len(tips) == 1, "conflicting replacement schedule")
            last = adopted[tips.pop()]
            previous, parent = last["id"], last["version"]
            require(approval["supersedes"] == previous, "wrong replacement scope or scheduled successor")
            require(moment(last["at"]) < moment(now) and
                    business_time(last.get("effective_at", last["at"])) < start,
                    "noncausal replacement")
            require(not last.get("until") or business_time(last["until"]) <= start,
                    "overlapping replacement interval")
            document = next(v["document"] for v in prior["revisions"] if v["version"] == parent)
    require(approval["supersedes"] == previous, "wrong replacement scope or previous decision")
    folder = reader.folder / "adoptions" / secrets.token_hex(16)
    body = approval["body"].encode("utf-8")
    def source(name, sha):
        return dict(path=str((folder / name).relative_to(reader.folder)), sha256=sha)
    revision = dict(document=document, purpose=purpose, version=version, stage="CANDIDATE",
                    parent=parent, source=source("body.md", hashlib.sha256(body).hexdigest()), materials=[])
    decision = dict(scope=reader.scope, id=key, purpose=purpose, version=version, kind="ADOPT",
                    at=now, by=approval["by"], quote=approval["quote"], reason=approval["reason"],
                    supersedes=previous, revision_sha256=ds.digest(revision))
    ref = dict(id=key, purpose=purpose, source=source("decision.json", ds.digest(decision)))
    entries = reader.ledger + [dict(decision=ref, revision=revision,
                                    registered_at=now, authority=approval["authority"],
                                    approval_sha256=ds.digest(approval), effective_at=effective, until=until)]
    required_ids = {k: list(v) for k, v in reader.required_decisions.items()}
    required_ids.setdefault(purpose, []).append(key)
    head = dict(schema="b-manifest/1", scope=reader.scope, base_sha256=reader.base_digest,
                required=required_ids, entries=entries)
    for path in (folder, reader.head, reader.witness):
        reader.guard(path)
    folder.mkdir(mode=0o700, parents=True)
    reader.head.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "body.md").open("xb") as out:
        out.write(body)
        out.flush()
        os.fsync(out.fileno())
    replace(folder, "decision.json", decision)
    require(reader.read(revision["source"])[1] == "MATCH" and
            reader.proof(ref["source"])[0] == decision, "incomplete staged approval")
    recheck()
    replace(reader.head.parent, reader.head.name, head)
    replace(reader.folder, reader.witness.name, dict(count=len(entries), sha256=ds.digest(entries)))


def timeline(reader, purpose, versions, references):
    issues, history, adopted = [], [], {}
    intervals = {e["decision"]["id"]: e for e in reader.ledger}
    registered = {ref["id"] for ref in references}
    for key in reader.required_decisions.get(purpose, []):
        if key not in registered:
            issues.append({"id": key, "reason": "MISSING_DECISION_ENTRY"})
    for ref in references:
        event, state = reader.proof(ref["source"])
        if not event:
            issues.append({"id": ref["id"], "source": ref["source"], "reason": state})
            continue
        fields(event, "scope id purpose kind version revision_sha256 supersedes by at quote reason")
        require(event["id"] == ref["id"] and event["purpose"] == purpose, "wrong decision binding")
        version = versions[event["version"]]
        require(event["revision_sha256"] == ds.digest(version), "decision bound to different revision")
        require(event["kind"] in ("ADOPT", "DISCUSS", "DRAFT", "REJECT")
                and (event["kind"] == "ADOPT" or event["supersedes"] is None),
                "invalid decision")
        names = ("by", "quote", "reason")
        require(all(isinstance(event[name], str) for name in names), "invalid decision text")
        invalid = [k for k in names if not ds.visible_text(event[k])]
        ambiguous = [k for k in names if k not in invalid and ds.ambiguous_display(event[k])]
        if invalid or ambiguous:
            for keys, code in ((invalid, "EMPTY"), (ambiguous, "MANUAL_REVIEW")):
                if keys:
                    issues.append(dict(id=ref["id"], source=ref["source"], reason=code, fields=keys))
            # Preserve the original claim for review without conferring its asserted status.
            history.append(dict(event, source=ref["source"], kind="UNCONFIRMED",
                                reported_kind=event["kind"]))
            continue
        if business_time(event["at"]) > reader.known_at:
            continue
        entry = intervals.get(event["id"])
        if entry:
            require(entry["registered_at"] == event["at"], "wrong registration time")
            event = dict(event, effective_at=entry["effective_at"], until=entry["until"],
                         authority=entry["authority"], approval_sha256=entry["approval_sha256"])
        if business_time(event.get("effective_at", event["at"])) > reader.as_of:
            history.append(dict(event, source=ref["source"], kind="PENDING",
                                reported_kind=event["kind"]))
            continue
        if event["kind"] == "ADOPT":
            adopted[event["id"]] = event
        history.append({**event, "source": ref["source"]})
    history.sort(key=lambda e: (moment(e["at"]), e["id"]))
    heads = set(adopted)
    if not issues:
        check_chain(adopted, "supersedes", lambda e: e["purpose"])
        for event in adopted.values():
            prev = event["supersedes"]
            if prev:
                require(moment(event["at"]) > moment(adopted[prev]["at"]), "noncausal decision")
                heads.discard(prev)
    else:
        # An unread decision may supersede any visible head. Do not revive its predecessor.
        heads.clear()
    for key in list(heads):
        until = adopted[key].get("until")
        if until and business_time(until) <= reader.as_of:
            heads.remove(key)
    return history, {key: adopted[key]["version"] for key in heads}, issues


def decide(reader, purpose, rows, references, requested):
    """Resolve adoption without using filenames, list order or trial results."""
    versions = unique(rows, "version")
    check_chain(versions, "parent", lambda v: v["document"])
    history, heads, issues = timeline(reader, purpose, versions, references)
    conflict = len(heads) > 1
    current = next(iter(heads.values())) if len(heads) == 1 else None
    head_versions = set(heads.values())
    content = {}
    states = {}
    for event in history:
        key = event["version"]
        if event["kind"] == "ADOPT":
            require(states.get(key) != "REJECTED", "conflicting adoption")
            states[key] = "SUPERSEDED" if heads else "UNCONFIRMED"
        elif event["kind"] == "REJECT":
            require(key not in states, "conflicting rejection")
            states[key] = "REJECTED"
    for key, version in versions.items():
        raw, state = reader.read(version["source"])
        if state != "MATCH":
            issues.append({"version": key, "source": version["source"], "reason": state})
        related = []
        for pin in version["materials"]:
            try:
                item = materials.local_item(pin)
                related.append({"reference": pin, **item})
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                issues.append({"version": key, "reason": "MATERIAL_UNAVAILABLE", "reference": pin})
                if state == "MATCH":
                    state = "INCOMPLETE"
        if state == "MATCH":
            content[key] = raw
        role = states.get(key, version["stage"])
        if key in head_versions:
            role = "CONFLICT" if conflict else "UNCONFIRMED"
        version.update(integrity=state, status=role, related=related)
    if current not in content:
        current = None
    if current:
        versions[current]["status"] = "CURRENT"
    state = "INCOMPLETE" if issues else "NO_DECISION"
    if conflict:
        state = "CONFLICT"
    elif current:
        state = "CURRENT"
    result = {"status": state, "current": current, "decisions": history,
              "heads": sorted(heads), "revisions": list(versions.values()), "issues": issues}
    chosen = requested if requested is not None else current
    if chosen is not None:
        require(chosen in versions, "unknown revision")
        result["selected"] = {"version": chosen, "text": content.get(chosen),
                              "status": versions[chosen]["status"]}
    return result


def trials(reader, rows):
    result = []
    for key, row in unique(rows, "id").items():
        fields(row, "id stage version entry data_id destination tested untested retention")
        require(row["stage"] in ("PROTOTYPE", "CANDIDATE"), "unknown trial stage")
        identifier(row["version"])
        identifier(row["data_id"])
        dest = portfolio.relative(row["destination"])
        reader.guard(reader.folder / dest)
        fields(row["entry"], "path sha256")
        ds.sha(row["entry"]["sha256"])
        for name in ("tested", "untested"):
            require(isinstance(row[name], list) and all(ds.text(s) for s in row[name]),
                    "invalid test scope")
        require(not set(row["tested"]).intersection(row["untested"]), "ambiguous test scope")
        state = "NOT_RETAINED"
        if row["retention"] is not None:
            grant, status = reader.proof(row["retention"])
            state = "GRANT_" + status
            if grant:
                fields(grant, "scope kind trial_sha256 by at quote")
                subject = {k: v for k, v in row.items() if k != "retention"}
                require(grant["kind"] == "RETAIN" and grant["trial_sha256"] == ds.digest(subject),
                        f"invalid retention for {key}")
                _, verified = reader.verified_bytes(row["entry"])
                state = "RECOVERABLE" if verified == "MATCH" else verified
        result.append({**row, "state": state, "deployment": "UNKNOWN", "approval": "UNKNOWN"})
    return result


def inspect(selection, purpose=None, version=None, *, as_of=None, known_at=None):
    reader = Originals(selection)
    if as_of is not None:
        reader.as_of = business_time(as_of)
    if known_at is not None:
        reader.known_at = business_time(ds.timestamp(known_at))
    row, revision = reader.catalog()
    result = {"schema": SCHEMA, **reader.scope, "catalog_sha256": revision,
              "directory": str(reader.folder.relative_to(ds.BASE)),
              "access": "READ_ONLY", "purposes": {}, "trials": []}
    if row is None:
        return {**result, "status": "MISSING", "issues": ["catalog.json"]}
    if known_at is not None:
        # Do not advertise later revisions or paths in an earlier knowledge view.
        unseen = [e for e in reader.ledger if business_time(e["registered_at"]) > reader.known_at]
        omitted = {e["decision"]["id"] for e in unseen}
        row["decisions"] = [r for r in row["decisions"] if r["id"] not in omitted]
        row["revisions"] = [r for r in row["revisions"] if all(r != e["revision"] for e in unseen)]
        reader.required_decisions = {k: [v for v in values if v not in omitted]
                                     for k, values in reader.required_decisions.items() if set(values) - omitted}
        if not row["revisions"]:
            return dict(result, status="NO_KNOWN_REVISION")
    groups, decisions = defaultdict(list), defaultdict(list)
    require(isinstance(row["revisions"], list), "invalid revisions")
    for item in row["revisions"]:
        fields(item, "version parent purpose document stage source materials")
        identifier(item["document"])
        require(item["stage"] in ("DRAFT", "CANDIDATE") and isinstance(item["materials"], list),
                "invalid revision")
        groups[identifier(item["purpose"])].append(item)
    require(groups, "empty catalog")
    for required in reader.required_decisions:
        groups.setdefault(required, [])
    for ref in unique(row["decisions"], "id").values():
        fields(ref, "id purpose source")
        require(ref["purpose"] in groups, "unknown decision purpose")
        decisions[ref["purpose"]].append(ref)
    require(purpose is None or purpose in groups, "unknown purpose")
    require(version is None or purpose, "specify a purpose for revision lookup")
    for key in sorted(groups):
        if not purpose or purpose == key:
            result["purposes"][key] = decide(reader, key, groups[key], decisions[key], version)
    if not purpose:
        result["trials"] = trials(reader, row["trials"])
    complete = all(p["current"] and not p["issues"] for p in result["purposes"].values())
    complete = complete and all(t["state"] == "RECOVERABLE" for t in result["trials"])
    result["status"] = "OK" if complete else "INCOMPLETE"
    return result


def query(registry, project, change, purpose=None, version=None):
    registry = Path(registry).absolute()
    data, before = ds.load(registry, guard=ds.local_path)
    selection = portfolio.select(data, registry.parent, project, change)
    result = inspect(selection, purpose, version)
    require(inspect(selection, purpose, version) == result, "documents changed during query")
    require(ds.load(registry, guard=ds.local_path)[1] == before, "registry changed during query")
    reader = Originals(selection)
    require(reader.catalog()[1] == result["catalog_sha256"], "catalog changed during query")
    orphans = reader.unregistered()
    if orphans:
        result["unregistered"] = orphans
    return dict(result, partial=purpose is not None, checked_purposes=sorted(result["purposes"]),
                trials_checked=purpose is None and result["status"] != "MISSING")


def summary(result):
    lines = [f"{result['project']} · {result['change']}  {result['status']}",
             f"Source directory  {result['directory']}"]
    if result.get("partial"):
        lines.append("Selected purpose only. Other purposes and trial records were not checked.")
    if result["status"] == "MISSING":
        lines.append("Cannot verify the current version without catalog.json.")
    for path in result.get("unregistered", []):
        lines.append(f"Unregistered source  {path}")
    for purpose, row in result["purposes"].items():
        current = row["current"] or "unconfirmed"
        lines.append("")
        lines.append(f"{purpose}  Current version {current}  {row['status']}")
        if row["current"] and row["issues"]:
            lines.append("The current version is available. Other versions have gaps.")
        if row["status"] == "CONFLICT":
            lines.append("Conflicting adoptions  " + ", ".join(row["heads"]))
        for event in row["decisions"]:
            previous = event["supersedes"]
            action = {"PENDING": "Pending", "UNCONFIRMED": "Unverified source", "DISCUSS": "Discussed", "DRAFT": "Draft allowed", "REJECT": "Rejected",
                      "ADOPT": f"Supersedes {previous}" if previous else "Adopted"}[event["kind"]]
            lines.append(f"{event['id']} {action} · {event['by']} · {event['at']}")
            lines.append(f"  {event['version']} [{event['quote']}] {event['reason']} "
                         f"({event['source']['path']})")
        for version in row["revisions"]:
            lines.append(f"  {version['version']}  {version['status']}  "
                         f"{version['integrity']}  {version['source']['path']}")
        for issue in row["issues"]:
            fields_missing = ", ".join(issue.get("fields", []))
            lines.append(f"Gap  {issue.get('version') or issue.get('id')}  {issue['reason']} {fields_missing}".rstrip())
        if "selected" in row:
            selected = row["selected"]
            lines.append(f"Viewing {selected['version']} ({selected['status']})")
            body = selected["text"] or "Cannot verify this version."
            lines.extend("  │ " + line for line in body.rstrip().split("\n"))
    for item in result["trials"]:
        lines.append(f"{item['stage']} {item['id']}  {item['version']}  {item['state']}  "
                     f"{item['entry']['path']}")
    if result["trials"]:
        lines.append("Trial records do not establish approval or deployment.")
    return "\n".join(map(ds.display, lines))
