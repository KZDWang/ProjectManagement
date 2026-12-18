"""Create synthetic originals for the roadmap examples, never write real decisions."""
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
                 "kind": kind, "by": "合成样本负责人", "quote": quote, "reason": reason,
                 "at": f"2026-01-02T03:{n:02}:00Z", "supersedes": previous}
        record["decisions"].append({"id": key, "purpose": row["purpose"],
                                    "source": put("decisions/" + key + ".json", encode(event))})
        return key

    if project == "reports":
        first = add("spec", "v1", None, "导出报告以标题为唯一列。")
        second = add("spec", "v2", "v1", "导出报告包含标题和日期，日期格式为 YYYY-MM-DD。")
        extra = add("spec", "v3", "v2", "候选方案增加内部备注列。")
        draft = add("spec", "v4", "v2", "讨论按日期倒序输出。", "DRAFT")
        first_id = decide(first, "ADOPT", "采纳只含标题的版本。", "先验证单列导出。")
        decide(second, "ADOPT", "改用标题和日期两列。", "同名报告需要用日期区分。", first_id)
        decide(extra, "REJECT", "不采用内部备注列。", "备注不在交付范围内。")
        decide(draft, "DISCUSS", "这个建议不错。", "仅讨论排序方式。")
        decide(draft, "DRAFT", "允许整理为草稿。", "保留备选，待后续评审。")
        checklist = add("acceptance", "check-1", None, "验证标题、日期格式和同名报告，确认不含内部备注。")
        decide(checklist, "ADOPT", "采用两列导出清单。", "对应已采纳的两列规格。")
        for key, stage, tests in [("p1", "PROTOTYPE", ["单列预览"]),
                                  ("p2", "PROTOTYPE", ["双列预览"]),
                                  ("rc1", "CANDIDATE", [])]:
            trial = {"id": key, "stage": stage, "version": "build-" + key,
                     "entry": put(f"trials/{key}/preview.txt", "离线预览 " + key + "\n"),
                     "data_id": "synthetic-" + key, "destination": "runs/" + key,
                     "tested": tests, "untested": ["发布", "真实服务"]}
            grant = {"scope": source.scope, "kind": "RETAIN", "by": "合成样本负责人",
                     "at": "2026-01-02T04:00:00Z", "quote": "允许保留该版合成预览。",
                     "trial_sha256": ds.digest(trial)}
            trial["retention"] = put("grants/" + key + ".json", encode(grant))
            record["trials"].append(trial)
    elif project == "templates":
        first = add("spec", "v1", None, "模板目录按名称排列。")
        decide(first, "ADOPT", "采用按名称排列的版本。", "方便定位模板。")
    put("catalog.json", encode(record))


if __name__ == "__main__":
    for name in ("reports", "templates"):
        create(ds.BASE / "portfolio.json", name, "T-01")
    print("Created synthetic originals for reports and templates.")
