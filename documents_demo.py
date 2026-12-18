"""Create synthetic originals for local examples. Never write real decisions."""
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devstatus as ds
import documents
import portfolio


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def create(registry, project, change):
    ds.require(project in ("reports", "templates"), "no document example for this project")
    data, _ = ds.load(registry, guard=ds.local_path)
    selection = portfolio.select(data, registry.parent, project, change)
    source = documents.Originals(selection)
    root = source.folder
    root.mkdir(parents=True, exist_ok=False)

    def put(relative, content):
        path = ds.local_path(root / portfolio.relative(relative))
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode("utf-8")
        with path.open("xb") as stream:
            stream.write(raw)
        return {"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}

    record = {"schema": "catalog/1", "scope": source.scope, "revisions": [],
              "decisions": [], "trials": []}

    def add(purpose, key, parent, body, stage="CANDIDATE"):
        row = {"document": project + "-" + purpose, "purpose": purpose, "version": key,
               "parent": parent, "source": put(key + "/guide.md", body + "\n"),
               "stage": stage, "materials": []}
        record["revisions"].append(row)
        return row

    def decide(row, kind, quote, reason, previous=None):
        n = len(record["decisions"]) + 1
        key = "D" + str(n)
        event = {"scope": source.scope, "id": key, "purpose": row["purpose"],
                 "version": row["version"], "revision_sha256": ds.digest(row),
                 "kind": kind, "by": "Sample owner", "quote": quote, "reason": reason,
                 "at": f"2026-01-02T03:{n:02}:00Z", "supersedes": previous}
        record["decisions"].append({"id": key, "purpose": row["purpose"],
                                    "source": put("decisions/" + key + ".json", encode(event))})
        return key

    if project == "reports":
        first = add("spec", "v1", None, "Export the title as the only column.")
        second = add("spec", "v2", "v1", "Export the title and date. Use YYYY-MM-DD for the date.")
        extra = add("spec", "v3", "v2", "Add a column for internal notes.")
        draft = add("spec", "v4", "v2", "Consider sorting the output by date, newest first.", "DRAFT")
        first_id = decide(first, "ADOPT", "Adopt the title-only version.", "Check a single column first.")
        decide(second, "ADOPT", "Switch to title and date.", "The date distinguishes reports with the same title.", first_id)
        decide(extra, "REJECT", "Reject the internal notes column.", "Internal notes are out of scope.")
        decide(draft, "DISCUSS", "That sounds useful.", "Discuss the sort order only.")
        decide(draft, "DRAFT", "Save a draft.", "Keep this option for review.")
        checklist = add("acceptance", "check-1", None, "Verify titles, date format and duplicate names. Exclude internal notes.")
        decide(checklist, "ADOPT", "Adopt the two-column checklist.", "This matches the adopted two-column specification.")
        for key, stage, tests in [("p1", "PROTOTYPE", ["one-column preview"]),
                                  ("p2", "PROTOTYPE", ["two-column preview"]),
                                  ("rc1", "CANDIDATE", [])]:
            trial = {"id": key, "stage": stage, "version": "build-" + key,
                     "entry": put(f"trials/{key}/preview.txt", "Offline preview " + key + "\n"),
                     "data_id": "synthetic-" + key, "destination": "runs/" + key,
                     "tested": tests, "untested": ["release", "live service"]}
            grant = {"scope": source.scope, "kind": "RETAIN", "by": "Sample owner",
                     "at": "2026-01-02T04:00:00Z", "quote": "Keep this synthetic preview.",
                     "trial_sha256": ds.digest(trial)}
            trial["retention"] = put("grants/" + key + ".json", encode(grant))
            record["trials"].append(trial)
    elif project == "templates":
        first = add("spec", "v1", None, "Sort templates by name.")
        decide(first, "ADOPT", "Adopt alphabetical order.", "Make templates easier to find.")
    put("catalog.json", encode(record))


if __name__ == "__main__":
    for name in ("reports", "templates"):
        create(ds.BASE / "portfolio.json", name, "T-01")
    print("Created synthetic originals for reports and templates.")
