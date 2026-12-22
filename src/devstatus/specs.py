"""Specification version tracking, adoption chain (DRAFT vs ADOPT), bi-temporal queries, and Markdown link validation."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote

from .atomic import (
    atomic_write_bytes,
    atomic_write_json,
    canonical_bytes,
    file_lock,
    has_bidi_override,
    load_json_file,
    loads_strict,
    now_utc_iso,
    parse_timestamp,
    sha256_bytes,
    validate_id,
    visible_text,
)
from .errors import BlockedError, IntegrityError, ValidationError
from .policy import require_access
from .store import ProjectStore, resolve_effective_control

SPEC_DECISION_SCHEMA = "devstatus-spec-decision/2"
DECISION_KINDS = frozenset({"DRAFT", "ADOPT", "REJECT", "DISCUSS"})


def parse_markdown_structure(text: str) -> Tuple[Set[str], List[str], List[Dict[str, Any]]]:
    """Extract GitHub-style heading anchors and relative Markdown links, flagging broken definitions."""
    anchors: Set[str] = set()
    links: List[str] = []
    issues: List[Dict[str, Any]] = []
    definitions: Set[str] = set()
    references: Set[str] = set()

    def norm_label(raw: str) -> str:
        return " ".join(raw.casefold().split())

    fence: Optional[str] = None
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is not None:
            if marker and marker.group(1).startswith(fence) and not marker.group(2).strip():
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            continue

        title = re.match(r"^ {0,3}#{1,6}\s+(.+)$", line)
        if title:
            heading = re.sub(r"\s+#+\s*$", "", title.group(1))
            heading = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", heading)
            base = re.sub(r"[^\w -]", "", heading.strip().casefold()).replace(" ", "-")
            slug, idx = base, 0
            while slug in anchors:
                idx += 1
                slug = f"{base}-{idx}"
            anchors.add(slug)

        stripped = re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", "", line)
        defn = re.match(r"^ {0,3}\[([^\]]+)\]:\s*(.*)$", stripped)
        if defn:
            key = norm_label(defn.group(1))
            if key in definitions:
                issues.append({"code": "DUPLICATE_LINK_DEFINITION", "label": key})
            definitions.add(key)
            targets = [defn.group(2)]
        else:
            targets = re.findall(r"\]\(([^)]*)\)", stripped)
            for left, right in re.findall(r"\[([^\]]*)\]\[([^\]]*)\]", stripped):
                references.add(norm_label(right or left))

        for target in targets:
            cleaned = re.sub(r"""\s+(?:"[^"]*"|'[^']*')$""", "", target.strip())
            if cleaned.startswith("<") and cleaned.endswith(">"):
                cleaned = cleaned[1:-1]
            if cleaned and not cleaned.lower().startswith(("http://", "https://", "mailto:")):
                links.append(cleaned)

    for missing_ref in sorted(references - definitions):
        issues.append({"code": "MISSING_LINK_DEFINITION", "label": missing_ref})

    return anchors, links, issues


def validate_markdown_file(
    doc_path: Path, workspace_root: Path, authorize: Optional[Callable[[Path], None]] = None,
    *, origin: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Verify UTF-8 visibility, bidi safety, relative link targets, and target heading anchors."""
    issues: List[Dict[str, Any]] = []
    try:
        raw = doc_path.read_bytes()
    except FileNotFoundError:
        return [{"code": "MISSING_SPEC_FILE", "path": _rel_display(doc_path, workspace_root)}]

    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        return [{"code": "INVALID_UTF8", "path": _rel_display(doc_path, workspace_root)}]

    if not visible_text(body):
        issues.append({"code": "EMPTY_MARKDOWN", "path": _rel_display(doc_path, workspace_root)})
    if has_bidi_override(body):
        issues.append({"code": "AMBIGUOUS_BIDI", "path": _rel_display(doc_path, workspace_root)})

    own_anchors, links, parse_issues = parse_markdown_structure(body)
    for item in parse_issues:
        issues.append({**item, "path": _rel_display(doc_path, workspace_root)})

    anchor_cache: Dict[Path, Optional[Set[str]]] = {doc_path.resolve(): own_anchors}

    for link in links:
        raw_target, _, raw_anchor = link.partition("#")
        name = unquote(raw_target).strip()
        anchor = unquote(raw_anchor).strip().casefold()
        if not name and not anchor:
            issues.append({"code": "EMPTY_LINK", "link": link})
            continue
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", name) or name.startswith("/") or "\\" in name:
            issues.append({"code": "UNSUPPORTED_LINK", "link": link})
            continue

        # Keep resolving relative links beside the original document after archival.
        source = origin or doc_path
        target_file = (source.parent / name).resolve() if name else doc_path.resolve()
        if target_file == source:
            target_file = doc_path.resolve()
        if target_file != workspace_root and workspace_root not in target_file.parents:
            issues.append({"code": "LINK_OUTSIDE_WORKSPACE", "link": link})
            continue
        require_access(target_file)
        if authorize:
            authorize(target_file)
        if not target_file.is_file():
            issues.append({"code": "BROKEN_REFERENCE", "link": link, "target": _rel_display(target_file, workspace_root)})
            continue

        if anchor and target_file.suffix.lower() == ".md":
            if target_file not in anchor_cache:
                try:
                    t_body = target_file.read_text(encoding="utf-8")
                    t_anchors, _, _ = parse_markdown_structure(t_body)
                    anchor_cache[target_file] = t_anchors
                except (OSError, UnicodeDecodeError):
                    anchor_cache[target_file] = None
            known_anchors = anchor_cache[target_file]
            if known_anchors is not None and anchor not in known_anchors:
                issues.append(
                    {
                        "code": "MISSING_ANCHOR",
                        "link": link,
                        "anchor": anchor,
                        "target": _rel_display(target_file, workspace_root),
                    }
                )
    return issues


def _rel_display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _witness_path(store: ProjectStore, task_id: str) -> Path:
    return store.task_dir(task_id) / "decisions.witness.json"


def _read_decision_chain(store: ProjectStore, task_id: str) -> List[Dict[str, Any]]:
    ledger_path = store.decisions_file(task_id)
    witness_file = _witness_path(store, task_id)
    if not ledger_path.is_file():
        if witness_file.is_file():
            raise IntegrityError(
                "MISSING_DECISION_LEDGER",
                f"Decision ledger for task '{task_id}' is missing while witness exists.",
            )
        return []

    raw_lines = [ln for ln in ledger_path.read_bytes().splitlines() if ln.strip()]
    entries: List[Dict[str, Any]] = []
    prev_sha: Optional[str] = None
    seen_ids: Set[str] = set()

    for expected_n, raw_line in enumerate(raw_lines, 1):
        entry = loads_strict(raw_line)
        if not isinstance(entry, dict) or entry.get("schema") != SPEC_DECISION_SCHEMA:
            raise IntegrityError("INVALID_DECISION_ENTRY", f"Invalid decision schema at line {expected_n}.")
        if entry.get("task_id") != task_id or entry.get("n") != expected_n or entry.get("previous") != prev_sha:
            raise IntegrityError(
                "BROKEN_DECISION_CHAIN",
                f"Spec decision chain broken at entry #{expected_n} for task '{task_id}'.",
            )
        did = validate_id(str(entry.get("id", "")), "decision_id")
        if did.casefold() in seen_ids:
            raise IntegrityError("DUPLICATE_DECISION_ID", f"Duplicate decision ID '{did}' in task '{task_id}'.")
        seen_ids.add(did.casefold())
        line_sha = sha256_bytes(raw_line)
        entries.append({**entry, "entry_sha256": line_sha})
        prev_sha = line_sha

    if witness_file.is_file():
        witness, _ = load_json_file(witness_file)
        w_count = witness.get("count")
        w_head = witness.get("head")
        if not isinstance(w_count, int) or not (0 < w_count <= len(entries)):
            raise IntegrityError("DECISION_TRUNCATED", f"Decision ledger for '{task_id}' shorter than witness count.")
        if entries[w_count - 1]["entry_sha256"] != w_head:
            raise IntegrityError("DECISION_TAMPERED", f"Decision ledger head mismatch against witness for '{task_id}'.")

    return entries


def record_spec_decision(
    store: ProjectStore,
    task_id: str,
    *,
    source_file: Path,
    purpose: str = "spec",
    kind: str = "ADOPT",
    version: Optional[str] = None,
    by: str = "owner",
    reason: str = "Adopted specification",
    effective_at: Optional[str] = None,
    until: Optional[str] = None,
    copy_into_task: bool = True,
) -> Dict[str, Any]:
    """Record a spec DRAFT, ADOPT, or REJECT decision, pinning content SHA-256 and updating witness."""
    validate_id(task_id, "task_id")
    validate_id(purpose, "purpose")
    if kind not in DECISION_KINDS:
        raise ValidationError("INVALID_DECISION_KIND", f"Decision kind must be one of {sorted(DECISION_KINDS)}.")
    if not visible_text(by) or has_bidi_override(by) or not visible_text(reason) or has_bidi_override(reason):
        raise ValidationError("INVALID_DECISION_TEXT", "Decision author and reason must be non-empty visible text.")

    task_path = store.task_file(task_id)
    if not task_path.is_file():
        raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
    task_doc, _ = load_json_file(task_path)
    eff_control = resolve_effective_control(store, task_id, task_doc.get("control", {}))
    state = eff_control.get("state", "ACTIVE")
    if kind == "ADOPT" and state in ("PAUSED", "CLOSED"):
        raise BlockedError(
            f"TASK_{state}",
            f"Cannot adopt specification while task '{task_id}' is {state}.",
        )

    src_resolved = source_file.resolve()
    if store.workspace_root not in src_resolved.parents:
        raise BlockedError("OUTSIDE_WORKSPACE_READ", "The spec must be inside the authorized workspace.")
    store.require_task_source(task_id, src_resolved)
    if not src_resolved.is_file():
        raise ValidationError("SPEC_SOURCE_NOT_FOUND", f"Specification file not found: {source_file}")

    md_issues = validate_markdown_file(src_resolved, store.workspace_root, lambda p: store.require_task_source(task_id, p))
    blocking_md = [i for i in md_issues if i["code"] in ("INVALID_UTF8", "EMPTY_MARKDOWN", "AMBIGUOUS_BIDI", "BROKEN_REFERENCE", "MISSING_ANCHOR")]
    if kind == "ADOPT" and blocking_md:
        raise BlockedError(
            "SPEC_MARKDOWN_INVALID",
            f"Cannot adopt '{source_file.name}' due to Markdown integrity issues: {blocking_md[0]['code']}.",
            details={"issues": blocking_md},
        )

    raw_bytes = src_resolved.read_bytes()
    content_sha = sha256_bytes(raw_bytes)

    lock_path = store.runtime_dir / "locks" / f"spec-{task_id}.lock"
    with file_lock(lock_path, exclusive=True):
        chain = _read_decision_chain(store, task_id)
        purpose_entries = [e for e in chain if e.get("purpose") == purpose]
        adopted_entries = [e for e in purpose_entries if e.get("kind") == "ADOPT"]

        used_versions = {str(e.get("version")) for e in purpose_entries}
        if version is None:
            n = len(purpose_entries) + 1
            while f"v{n}" in used_versions:
                n += 1
            version = f"v{n}"
        else:
            validate_id(version, "version")

        # A version number names one exact content forever: never rewrite an archived version file.
        same_version = [e for e in purpose_entries if str(e.get("version")) == version]
        if same_version:
            if any(e.get("content_sha256") != content_sha for e in same_version):
                raise ValidationError(
                    "SPEC_VERSION_EXISTS",
                    f"'{purpose}' version '{version}' already exists with different content. "
                    "Use a new --version (or omit it to get the next free one).",
                    details={"existing": [e["id"] for e in same_version]},
                )
            repeat = [e for e in same_version if e.get("kind") == kind or e.get("kind") == "ADOPT"]
            if repeat:
                return {**repeat[-1], "write": "ALREADY_RECORDED", "markdown_issues": md_issues}

        supersedes = adopted_entries[-1]["id"] if (kind == "ADOPT" and adopted_entries) else None

        now = now_utc_iso()
        eff = effective_at or now
        parse_timestamp(eff)
        if until is not None and parse_timestamp(until) <= parse_timestamp(eff):
            raise ValidationError("INVALID_INTERVAL", "Spec 'until' timestamp must be after 'effective_at'.")

        # A private task pins the project source directly. An edit must invalidate the pin.
        if copy_into_task and not store.personal:
            # Preserve the original default layout. Separate other purposes and
            # versions, including on case-insensitive macOS filesystems.
            folder = store.specs_dir(task_id)
            suffix = sha256_bytes(f"{purpose}/{version}".encode())
            dest_path = folder / "versions" / suffix / "spec.md"
            if purpose == "spec" and re.fullmatch(r"v[0-9]+", version):
                dest_path = folder / f"spec-{version}.md"
            stored_path = dest_path.relative_to(store.workspace_root).as_posix()
            if dest_path.resolve() != dest_path:
                raise ValidationError("UNSAFE_DESTINATION", "Spec archive cannot follow links.")
            if dest_path.exists():
                if dest_path.read_bytes() != raw_bytes:
                    raise ValidationError("SPEC_ARCHIVE_CONFLICT", "Refusing to overwrite an existing archive.")
            else:
                atomic_write_bytes(dest_path, raw_bytes)
            # An alias in an older checkout may itself be a pinned archive.
            alias = folder / f"{purpose}.md"
            reserved = {str(e["path"]).casefold() for e in chain}
            if kind == "ADOPT" and alias.relative_to(store.workspace_root).as_posix().casefold() not in reserved:
                atomic_write_bytes(alias, raw_bytes)
        else:
            if store.workspace_root not in src_resolved.parents:
                raise ValidationError("OUTSIDE_WORKSPACE", "Referenced spec file must live inside workspace.")
            stored_path = src_resolved.relative_to(store.workspace_root).as_posix()

        next_n = len(chain) + 1
        decision_id = f"{purpose}-{version}-{kind.lower()}-{next_n}"
        if len(decision_id) > 128:
            decision_id = "decision-" + sha256_bytes(decision_id.encode())
        prev_sha = chain[-1]["entry_sha256"] if chain else None

        entry: Dict[str, Any] = {
            "schema": SPEC_DECISION_SCHEMA,
            "task_id": task_id,
            "n": next_n,
            "previous": prev_sha,
            "id": decision_id,
            "purpose": purpose,
            "version": version,
            "kind": kind,
            "path": stored_path,
            "origin_path": _rel_display(src_resolved, store.workspace_root),
            "content_sha256": content_sha,
            "supersedes": supersedes,
            "by": by,
            "reason": reason,
            "at": now,
            "effective_at": eff,
            "until": until,
        }
        ledger = store.decisions_file(task_id)
        line_bytes = canonical_bytes(entry) + b"\n"
        atomic_write_bytes(ledger, (ledger.read_bytes() if ledger.exists() else b"") + line_bytes)
        new_head = sha256_bytes(line_bytes.rstrip(b"\n"))
        atomic_write_json(_witness_path(store, task_id), {"count": next_n, "head": new_head}, pretty=True)
        return {**entry, "entry_sha256": new_head, "markdown_issues": md_issues}


def inspect_specs(
    store: ProjectStore,
    task_id: str,
    *,
    required_purposes: Optional[List[str]] = None,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate active adopted specifications, pending drafts, and file integrity at (as_of, known_at)."""
    now = now_utc_iso()
    when_key = parse_timestamp(as_of or now)
    known_key = parse_timestamp(known_at or now)

    chain = _read_decision_chain(store, task_id)
    by_purpose: Dict[str, List[Dict[str, Any]]] = {}
    for entry in chain:
        if parse_timestamp(entry["at"]) > known_key:
            continue
        by_purpose.setdefault(entry["purpose"], []).append(entry)

    for req in required_purposes or []:
        by_purpose.setdefault(req, [])

    purposes_out: Dict[str, Any] = {}
    issues: List[Dict[str, Any]] = []

    for purpose in sorted(by_purpose):
        entries = by_purpose[purpose]
        current_adopted: Optional[Dict[str, Any]] = None
        latest_draft: Optional[Dict[str, Any]] = None
        history_out: List[Dict[str, Any]] = []

        for e in entries:
            eff_key = parse_timestamp(e.get("effective_at") or e["at"])
            until_val = e.get("until")
            expired = until_val is not None and parse_timestamp(until_val) <= when_key
            future = eff_key > when_key
            status_tag = "PENDING" if future else ("EXPIRED" if expired else "EFFECTIVE")
            history_out.append({**e, "temporal_status": status_tag})

            if future or expired:
                continue
            if e["kind"] == "ADOPT":
                current_adopted = e
            elif e["kind"] == "REJECT" and current_adopted and e.get("supersedes") == current_adopted["id"]:
                current_adopted = None
            elif e["kind"] == "DRAFT":
                latest_draft = e

        integrity = "NONE"
        md_gaps: List[Dict[str, Any]] = []
        if current_adopted is not None:
            spec_file = store.workspace_root / current_adopted["path"]
            if store.workspace_root not in spec_file.resolve().parents:
                raise BlockedError("OUTSIDE_WORKSPACE_READ", "Spec archive leaves the authorized workspace.")
            store.require_task_source(task_id, spec_file)
            if not spec_file.is_file():
                integrity = "MISSING"
                issues.append({"code": "SPEC_FILE_MISSING", "purpose": purpose, "path": current_adopted["path"]})
            else:
                actual_sha = sha256_bytes(spec_file.read_bytes())
                if actual_sha != current_adopted["content_sha256"]:
                    integrity = "MODIFIED_UNADOPTED"
                    issues.append(
                        {
                            "code": "SPEC_DRIFT",
                            "purpose": purpose,
                            "version": current_adopted["version"],
                            "path": current_adopted["path"],
                        }
                    )
                else:
                    origin = store.workspace_root / (current_adopted.get("origin_path") or current_adopted["path"])
                    store.require_task_source(task_id, origin)
                    md_gaps = validate_markdown_file(
                        spec_file, store.workspace_root, lambda p: store.require_task_source(task_id, p), origin=origin,
                    )
                    integrity = "MATCH" if not md_gaps else "MARKDOWN_ISSUES"
                    for g in md_gaps:
                        issues.append({**g, "purpose": purpose})
        elif required_purposes and purpose in required_purposes:
            issues.append(
                {
                    "code": "UNADOPTED_DRAFT_ONLY" if latest_draft else "MISSING_REQUIRED_SPEC",
                    "purpose": purpose,
                }
            )

        purposes_out[purpose] = {
            "status": (
                "ADOPTED"
                if (current_adopted and integrity == "MATCH")
                else ("DRIFTED" if current_adopted else ("DRAFT_ONLY" if latest_draft else "UNSPECIFIED"))
            ),
            "current_version": current_adopted["version"] if current_adopted else None,
            "current": (
                {
                    "id": current_adopted["id"],
                    "version": current_adopted["version"],
                    "path": current_adopted["path"],
                    "origin_path": current_adopted.get("origin_path"),
                    "content_sha256": current_adopted["content_sha256"],
                    "by": current_adopted["by"],
                    "at": current_adopted["at"],
                    "integrity": integrity,
                }
                if current_adopted
                else None
            ),
            "latest_draft": (
                {
                    "id": latest_draft["id"],
                    "version": latest_draft["version"],
                    "path": latest_draft["path"],
                    "at": latest_draft["at"],
                }
                if latest_draft
                else None
            ),
            "decisions_count": len(history_out),
            "history": history_out,
            "markdown_issues": md_gaps,
        }

    overall_ok = all(
        p["status"] == "ADOPTED"
        for name, p in purposes_out.items()
        if not required_purposes or name in required_purposes
    )
    if required_purposes and not purposes_out:
        overall_ok = False

    return {
        "task_id": task_id,
        "status": "OK" if (overall_ok and not issues) else "INCOMPLETE",
        "purposes": purposes_out,
        "issues": issues,
        "pins": {
            name: {
                "version": info["current"]["version"],
                "content_sha256": info["current"]["content_sha256"],
                "path": info["current"]["path"],
            }
            for name, info in purposes_out.items()
            if info["current"] is not None and info["current"]["integrity"] == "MATCH"
        },
    }
