"""Synthetic project boundaries, decision chains, and revision recovery."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import devstatus as ds
import documents as docs
import documents_demo as demo
import materials


class DocumentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.registry = self.base / "portfolio.json"
        cfg = json.loads((ds.BASE / "portfolio.json").read_text())
        for project, data in cfg["projects"].items():
            data["root"] = "samples/" + project
        self.registry.write_text(json.dumps(cfg))
        for project in ("reports", "templates"):
            demo.create(self.registry, project, "T-01")
        self.folder = self.base / "samples/reports/documents/T-01"
        self.path = self.folder / "catalog.json"
        self.catalog = json.loads(self.path.read_text())

    def save(self):
        self.path.write_text(demo.encode(self.catalog))

    def event(self, index, **changes):
        ref = self.catalog["decisions"][index]["source"]
        path = self.folder / ref["path"]
        data = json.loads(path.read_text())
        data.update(changes)
        path.write_text(demo.encode(data))
        ref["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.save()

    def query(self, purpose=None, version=None):
        return docs.query(self.registry, "reports", "T-01", purpose, version)

    def test_current_history_and_same_name_across_projects(self):
        row = self.query()
        spec = row["purposes"]["spec"]
        self.assertEqual(row["status"], "OK")
        self.assertEqual(spec["current"], "v2")
        self.assertEqual(row["purposes"]["acceptance"]["current"], "check-1")
        self.assertEqual(spec["decisions"][1]["supersedes"], "D1")
        self.assertIn("date", spec["decisions"][1]["reason"])
        self.assertEqual([x["status"] for x in spec["revisions"]],
                         ["SUPERSEDED", "CURRENT", "REJECTED", "DRAFT"])
        old = self.query("spec", "v1")["purposes"]["spec"]
        self.assertEqual(old["current"], "v2")
        self.assertIn("title", old["selected"]["text"])
        other = docs.query(self.registry, "templates", "T-01", "spec")
        self.assertEqual(other["purposes"]["spec"]["current"], "v1")
        self.assertNotIn("title", json.dumps(other, ensure_ascii=False))
        self.assertEqual(docs.query(self.registry, "lab", "NEW-7")["status"], "MISSING")

    def test_file_order_is_not_authority(self):
        self.catalog["revisions"].reverse()
        self.catalog["decisions"].reverse()
        self.save()
        self.assertEqual(self.query("spec")["purposes"]["spec"]["current"], "v2")

    def test_only_discussion_and_draft_have_no_authority(self):
        # This fixture never had an adoption. Missing registered decisions are tested separately.
        cfg = json.loads(self.registry.read_text())
        cfg["projects"]["reports"]["changes"]["T-01"]["required_decisions"]["spec"] = ["D3", "D4", "D5"]
        self.registry.write_text(json.dumps(cfg))
        self.catalog["decisions"] = self.catalog["decisions"][2:]
        self.save()
        spec = self.query("spec")["purposes"]["spec"]
        self.assertIsNone(spec["current"])
        self.assertEqual(spec["status"], "NO_DECISION")

    def test_parallel_adoptions_quarantined_not_last_one_wins(self):
        self.event(1, supersedes=None)
        spec = self.query()["purposes"]["spec"]
        self.assertEqual(spec["status"], "CONFLICT")
        self.assertIsNone(spec["current"])
        self.assertEqual(spec["heads"], ["D1", "D2"])

    def test_missing_catalog_entry_does_not_restore_previous_decision(self):
        before = self.query()
        missing = self.catalog["decisions"].pop(1)
        self.save()
        self.assertTrue((self.folder / missing["source"]["path"]).is_file())
        row = self.query()
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertIsNone(row["purposes"]["spec"]["current"])
        self.assertIn(dict(id="D2", reason="MISSING_DECISION_ENTRY"), row["purposes"]["spec"]["issues"])
        self.assertEqual(row["purposes"]["acceptance"]["current"], "check-1")
        self.catalog["decisions"].append(missing)
        self.save()
        self.assertEqual(self.query()["purposes"], before["purposes"])

    def test_time_order_and_one_line_metadata(self):
        self.event(0, at="2026-01-02T03:01:00.123456781Z")
        self.event(1, at="2026-01-02T04:01:00.123456782+01:00", quote="ok\nfake\trow\u2028end\u2029")
        row = self.query("spec")
        self.assertTrue(row["partial"])
        self.assertFalse(row["trials_checked"])
        self.assertEqual(row["purposes"]["spec"]["current"], "v2")
        display = docs.summary(row)
        self.assertNotIn("\nfake", display)
        self.assertNotIn("\u2028", display)
        self.assertIn("Selected purpose only", display)
        self.assertTrue(self.query()["trials_checked"])
        self.event(1, at="2026-01-02T03:01:00.1234567810Z")
        with self.assertRaisesRegex(ValueError, "noncausal"):
            self.query()

    def test_invisible_originals_and_mismatched_digest_with_missing_pin(self):
        row = self.catalog["revisions"][1]
        path = self.folder / row["source"]["path"]
        for text in ("\ufeff", " \u200b\n", "\0"):
            raw = text.encode()
            path.write_bytes(raw)
            row["source"]["sha256"] = hashlib.sha256(raw).hexdigest()
            self.event(1, revision_sha256=ds.digest(row))
            spec = self.query()["purposes"]["spec"]
            self.assertIsNone(spec["current"])
            self.assertEqual(spec["issues"][0]["reason"], "EMPTY")
        path.write_text("changed")
        row["materials"] = [dict(collection="missing", version="v1", item="a", sha256="a"*64)]
        self.event(1, revision_sha256=ds.digest(row))
        with patch.object(materials, "ROOT", self.base / "packs"):
            spec = self.query()["purposes"]["spec"]
        self.assertEqual(spec["revisions"][1]["integrity"], "MISMATCH")
        self.assertEqual({i["reason"] for i in spec["issues"]}, {"MISMATCH", "MATERIAL_UNAVAILABLE"})

    def test_relative_registry_and_case_aliased_version(self):
        relative = Path(os.path.relpath(self.registry))
        self.assertEqual(docs.query(relative, "reports", "T-01"), self.query())
        other = dict(self.catalog["revisions"][0], version="V1",
                     source={"path": "alternate.txt", "sha256": "f"*64})
        self.catalog["revisions"].append(other)
        self.save()
        with self.assertRaisesRegex(ValueError, "duplicate version"):
            self.query()

    def test_missing_decision_never_revives_predecessor(self):
        (self.folder / "decisions/D2.json").unlink()
        result = self.query()
        spec = result["purposes"]["spec"]
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(spec["issues"][0]["id"], "D2")
        self.assertIsNone(spec["current"])
        self.assertEqual(result["purposes"]["acceptance"]["current"], "check-1")

    def test_modified_original_and_removed_historical_source(self):
        (self.folder / "v2/guide.md").write_text("silent edit")
        (self.folder / "v1/guide.md").unlink()
        spec = self.query("spec", "v2")["purposes"]["spec"]
        self.assertEqual({i["reason"] for i in spec["issues"]}, {"MISMATCH", "MISSING"})
        self.assertIsNone(spec["current"])
        self.assertIsNone(spec["selected"]["text"])

    def test_rejects_cycles_duplicates_and_cross_purpose_substitution(self):
        row = self.catalog["revisions"][0]
        row["parent"] = "v2"
        self.save()
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.query()
        row["parent"] = None
        self.event(1, supersedes="D6")
        with self.assertRaisesRegex(ValueError, "broken"):
            self.query()
        self.event(1, supersedes="D1")
        self.catalog["revisions"].append(row)
        self.save()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.query()

    def test_subject_and_time_must_match(self):
        self.event(1, at="2025-01-01T01:00:00Z")
        with self.assertRaisesRegex(ValueError, "noncausal"):
            self.query()
        self.event(1, revision_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "different revision"):
            self.query()
        self.event(1, scope={"project": "templates", "change": "T-01", "target": "templates-local"})
        with self.assertRaisesRegex(ValueError, "scope"):
            self.query()

    def test_denied_paths_and_links(self):
        source = self.catalog["revisions"][3]["source"]
        file = self.folder / source["path"]
        file.unlink()
        file.symlink_to(self.folder / "v1/guide.md")
        with self.assertRaisesRegex(ValueError, "linked"):
            self.query()
        file.unlink()
        os.link(self.folder / "v1/guide.md", file)
        with self.assertRaisesRegex(ValueError, "linked"):
            self.query()
        file.unlink()
        source["path"] = "../other.md"
        self.save()
        with self.assertRaises(ValueError):
            self.query()

    def test_changed_during_query(self):
        real = docs.inspect
        def alter(*args):
            result = real(*args)
            (self.folder / "v2/guide.md").write_text("new")
            return result
        with patch.object(docs, "inspect", side_effect=alter):
            with self.assertRaisesRegex(ValueError, "changed during query"):
                self.query()

    def test_trials_distinct_and_no_implicit_release(self):
        trials = self.query()["trials"]
        self.assertEqual([t["stage"] for t in trials], ["PROTOTYPE", "PROTOTYPE", "CANDIDATE"])
        self.assertTrue(all(t["approval"] == t["deployment"] == "UNKNOWN" for t in trials))
        self.assertEqual(trials[-1]["tested"], [])
        trial = self.catalog["trials"][0]
        trial["retention"] = None
        # An unretained entry must not even be opened.
        file = self.folder / trial["entry"]["path"]
        file.unlink()
        file.symlink_to(self.folder / "v1/guide.md")
        (self.folder / "trials/p2/preview.txt").unlink()
        self.save()
        row = self.query()
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertEqual([t["state"] for t in row["trials"]],
                         ["NOT_RETAINED", "MISSING", "RECOVERABLE"])

    def test_copied_grant_and_shared_destination(self):
        trial = self.catalog["trials"][1]
        trial["retention"] = self.catalog["trials"][0]["retention"]
        self.save()
        with self.assertRaisesRegex(ValueError, "retention"):
            self.query()
        trial.update(retention=None, destination="RUNS/P1/sub")
        self.save()
        with self.assertRaisesRegex(ValueError, "destination"):
            self.query()

    def test_optional_public_material_is_pinned(self):
        with patch.object(materials, "ROOT", self.base / "public"):
            folder = materials.ROOT / "format"
            (folder / "versions").mkdir(parents=True)
            item = {"id": "rule", "title": "Format", "text": "Versioned rule"}
            raw = demo.encode({"collection": "format", "version": "v1", "upstream": "synthetic",
                               "license": "demo", "items": [item]}).encode()
            release = {"version": "v1", "sha256": hashlib.sha256(raw).hexdigest()}
            revision = self.catalog["revisions"][1]
            revision["materials"] = [{"collection": "format", "item": "rule", **release}]
            self.event(1, revision_sha256=ds.digest(revision))
            self.assertIsNone(self.query("spec")["purposes"]["spec"]["current"])
            (folder / "versions/v1.json").write_bytes(raw)
            (folder / "index.json").write_text(demo.encode({"collection":"format","releases":[release]}))
            self.assertEqual(self.query("spec")["purposes"]["spec"]["current"], "v2")
            (folder / "versions/v1.json").write_bytes(raw + b" ")
            self.assertIsNone(self.query("spec")["purposes"]["spec"]["current"])

    def test_unknown_task_duplicate_keys_and_no_overwrite(self):
        with self.assertRaises(KeyError):
            docs.query(self.registry, "templates", "missing")
        with self.assertRaises(FileExistsError):
            demo.create(self.registry, "reports", "T-01")
        self.path.write_text('{"scope":{},"scope":{}}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.query()

    def test_cli_from_empty_directory_and_read_only(self):
        for name in ("project-docs", "documents.py", "devstatus.py", "portfolio.py", "materials.py"):
            shutil.copy2(ds.BASE / name, self.base)
        cwd = self.base / "empty"
        cwd.mkdir()
        def snapshot():
            return {p.relative_to(self.base): (p.stat().st_mode, p.stat().st_mtime_ns,
                    hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
                    for p in self.base.rglob("*")}
        before = snapshot()
        cli = self.base / "project-docs"
        for folder in (self.base, cwd):
            row = json.loads(subprocess.check_output(
                [cli, "reports", "T-01", "spec"], cwd=folder, timeout=10))
            self.assertEqual(row["purposes"]["spec"]["current"], "v2")
            text = subprocess.check_output([cli, "reports", "T-01", "spec", "v1", "--text"],
                                           cwd=folder, text=True, timeout=10)
            for expected in ("Current version v2", "Viewing v1", "Supersedes D1", "title as the only column",
                             "Rejected", "Draft allowed", "Internal notes are out of scope"):
                self.assertIn(expected, text)
        self.assertEqual(before, snapshot())

    def test_task_rebinding_and_bad_revision_name(self):
        data = json.loads(self.registry.read_text())
        data["projects"]["reports"]["changes"]["T-01"]["target"] = "other"
        self.registry.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "catalog scope"):
            self.query()
        with self.assertRaisesRegex(ValueError, "unknown revision"):
            docs.query(self.registry, "templates", "T-01", "spec", "v2")

    def test_missing_draft_evidence_is_not_an_adoption_conflict(self):
        (self.folder / "decisions/D5.json").unlink()
        spec = self.query("spec")["purposes"]["spec"]
        self.assertEqual(spec["status"], "INCOMPLETE")
        self.assertIsNone(spec["current"])
        self.assertEqual(spec["heads"], [])

    def test_public_pack_optional_in_an_unrelated_purpose(self):
        with patch.object(materials, "local_item", side_effect=AssertionError("extra read")):
            revision = self.catalog["revisions"][1]
            revision["materials"] = [{"collection": "manual", "version": "v1",
                                      "item": "rule", "sha256": "a" * 64}]
            self.event(1, revision_sha256=ds.digest(revision))
            row = self.query("acceptance")
            self.assertEqual(row["status"], "OK")
            self.assertEqual(list(row["purposes"]), ["acceptance"])

    def test_unreadable_pack_is_local_to_its_revision(self):
        revision = self.catalog["revisions"][1]
        revision["materials"] = [{"collection": "manual", "version": "v1",
                                  "item": "rule", "sha256": "a" * 64}]
        self.event(1, revision_sha256=ds.digest(revision))
        with patch.object(materials, "local_item", side_effect=PermissionError):
            result = self.query()
            self.assertEqual(result["status"], "INCOMPLETE")
            self.assertEqual(result["purposes"]["acceptance"]["current"], "check-1")
            spec = result["purposes"]["spec"]
            self.assertIsNone(spec["current"])
            self.assertEqual(spec["issues"][0]["reason"], "MATERIAL_UNAVAILABLE")
            self.assertIn("title", self.query("spec", "v1")["purposes"]["spec"]["selected"]["text"])


    def test_unretained_trial_cannot_be_read_as_a_document(self):
        trial = self.catalog["trials"][0]
        trial["retention"] = None
        self.catalog["revisions"][1]["source"] = trial["entry"]
        self.event(1, revision_sha256=ds.digest(self.catalog["revisions"][1]))
        with patch.object(docs.Originals, "read", side_effect=AssertionError("opened before check")):
            with self.assertRaisesRegex(ValueError, "overlap"):
                self.query("spec")

    def test_reserved_paths_and_aliases_are_checked_before_read(self):
        trial = self.catalog["trials"][0]
        trial["retention"] = None
        for path in ("V2/Guide.md", "CATALOG.JSON", "decisions", "runs/p1/a"):
            with self.subTest(path=path):
                trial["entry"]["path"] = path
                self.save()
                with self.assertRaisesRegex(ValueError, "overlap"):
                    self.query("spec")

    def test_blank_adopted_original_cannot_be_current(self):
        source = self.catalog["revisions"][1]["source"]
        raw = "  \n\t".encode()
        (self.folder / source["path"]).write_bytes(raw)
        source["sha256"] = hashlib.sha256(raw).hexdigest()
        self.event(1, revision_sha256=ds.digest(self.catalog["revisions"][1]))
        spec = self.query("spec")["purposes"]["spec"]
        self.assertIsNone(spec["current"])
        self.assertEqual(spec["issues"][0]["reason"], "EMPTY")

    def test_catalog_cannot_share_trial_destinations_with_originals(self):
        trial = self.catalog["trials"][0]
        trial.update(destination="v2", retention=None)
        self.save()
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.query()


    def test_control_characters_are_inert_in_text_output(self):
        self.event(1, quote="test\x1b[2J\u202eforged")
        result = self.query()
        self.assertIn("\x1b", result["purposes"]["spec"]["decisions"][1]["quote"])
        display = docs.summary(result)
        self.assertNotIn("\x1b", display)
        self.assertNotIn("\u202e", display)
        self.assertIn("test", display)

    def test_non_utf8_document_affects_only_that_version(self):
        source = self.catalog["revisions"][1]["source"]
        (self.folder / source["path"]).write_bytes(b"\xff")
        source["sha256"] = hashlib.sha256(b"\xff").hexdigest()
        self.event(1, revision_sha256=ds.digest(self.catalog["revisions"][1]))
        result = self.query()
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["purposes"]["acceptance"]["current"], "check-1")
        self.assertEqual(result["purposes"]["spec"]["issues"][0]["reason"], "INVALID_UTF8")

    def test_four_projects_include_an_independent_unicode_manual_and_empty_lab(self):
        directory = self.base / "samples/manuals/documents/DOC-9"
        directory.mkdir(parents=True)
        scope = {"project": "manuals", "change": "DOC-9", "target": "manuals-local"}
        def put(name, value):
            raw = value.encode()
            (directory / name).write_bytes(raw)
            return {"path": name, "sha256": hashlib.sha256(raw).hexdigest()}
        revision = {"version": "first", "document": "guide", "stage": "CANDIDATE",
                    "purpose": "spec", "parent": None, "materials": [],
                    "source": put("Getting Started Ω.md", "installation guide")}
        event = dict(scope=scope, id="D1", purpose="spec", kind="ADOPT", version="first",
                     revision_sha256=ds.digest(revision), supersedes=None, by="editor",
                     at="2026-01-01T10:00:00+08:00", quote="adopt the guide", reason="available offline")
        ref = dict(id="D1", purpose="spec", source=put("decision.json", demo.encode(event)))
        put("catalog.json", demo.encode(dict(schema="catalog/1", scope=scope,
            revisions=[revision], decisions=[ref], trials=[])))
        for project, task, expected in [("manuals", "DOC-9", "first"), ("reports", "T-01", "v2"),
                                        ("templates", "T-01", "v1"), ("manuals", "DOC-9", "first")]:
            result = docs.query(self.registry, project, task)
            self.assertEqual(result["purposes"]["spec"]["current"], expected)
            self.assertEqual(result["status"], "OK")
        (directory / "decision.json").unlink()
        self.assertEqual(docs.query(self.registry, "manuals", "DOC-9")["status"], "INCOMPLETE")
        self.assertEqual(self.query()["status"], "OK")
        self.assertEqual(docs.query(self.registry, "lab", "NEW-7")["status"], "MISSING")


if __name__ == "__main__":
    unittest.main(verbosity=2)
