"""Create only synthetic examples in a new directory. Never refresh old receipts."""
import datetime
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devstatus as ds
import portfolio

DEMO = ds.BASE / ".local/portfolio-demo-v3"


def write(path, content):
    ds.local_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def init_repo(root, content):
    ds.local_path(root)
    root.mkdir(parents=True)
    ds.git(root, "init", "-q")
    for name, value in content.items():
        write(root / name, value)
    if content:
        ds.git(root, "add", "--", *content)
        ds.git(root, "-c", "user.name=DevStatus Demo", "-c", "user.email=demo@example.invalid",
               "commit", "-qm", "Synthetic baseline")


def add_receipt(base, registry, project, task, verdict, *, decision=None, scope="workspace"):
    """Fixture data, never a live test or a grant to execute."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    config, _ = ds.load(registry, guard=portfolio.no_links)
    selected = portfolio.select(config, registry.parent, project, task)
    ds.require(selected.boundary.root == base / project, "demo registry does not match example")
    view = selected.read()["workspace"]
    key = view["task_input_sha256" if scope == "task" else "input_sha256"]
    log = f"Synthetic passing test for {project}\n" if verdict == "PASS" else f"Fixture {project}: FAIL\n"
    folder = base / project / "records"
    write(folder / "test.log", log)
    row = {"project": project, "change": task, "verification": {
        "scope": scope, "input_sha256": key, "end_input_sha256": key,
        "suite": "synthetic", "verdict": verdict, "tested_at": now,
        "evidence": "test.log", "evidence_sha256": hashlib.sha256(log.encode()).hexdigest()
    }}
    if decision:
        row["decision"] = {"state": decision[0], "id": decision[1], "decided_at": now}
    write(folder / (task + ".json"), json.dumps(row, indent=2) + "\n")
    write(base / project / "private/marker.txt", f"forbidden-{project}\n")


def add_edge_examples(base, registry):
    portfolio.no_links(base)
    for name in ("manuals", "lab"):
        if (base / name).exists() or (base / name).is_symlink():
            raise FileExistsError("example already exists")
    docs = base / "manuals/Guides 1"
    init_repo(docs, {"docs/guide.md": "Missing required section\n"})
    add_receipt(base, registry, "manuals", "DOC-9", "FAIL", scope="task")
    write(docs / "notes.txt", "Untracked and out of scope\n")
    init_repo(base / "lab/drafts", {})
    write(base / "lab/drafts/guide.md", "First draft without a commit\n")
    write(base / "lab/private/marker.txt", "forbidden-lab\n")


def create(base, registry):
    base = Path(base).absolute()
    portfolio.no_links(base)
    base.mkdir(parents=True, exist_ok=False)
    init_repo(base / "reports/spec", {"guide.md": "Report export specification\n"})
    init_repo(base / "reports/app", {"export.py": "VERSION = 1\n"})
    init_repo(base / "templates/app", {"guide.md": "Template catalog specification\n"})
    add_receipt(base, registry, "reports", "T-01", "PASS", decision=("PAUSED", "report-review"))
    add_receipt(base, registry, "templates", "T-01", "PASS", decision=("RESUMED", "template-review"))
    write(base / "reports/app/export.py", "VERSION = 2\n")
    add_edge_examples(base, registry)


if __name__ == "__main__":
    create(DEMO, ds.BASE / "portfolio.json")
    print("Created four synthetic projects. Run ./project-status reports T-01")
