"""Cross-layer regressions using disposable remote-free inputs."""
import json
import shutil
import stat
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import devstatus as ds
import handoff
import impact_demo
import portfolio
import documents
import test_documents
import test_handoff
import impact
import portfolio_check as batch
import portfolio_demo
import recovery
import test_impact


class Consistency(unittest.TestCase):
    def fixture(self):
        case = test_impact.ImpactTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_late_change_after_both_readers(self):
        with tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-") as tmp:
            base = Path(tmp)
            for name in ("devstatus.py", "project-status", "portfolio.py", "portfolio.json",
                         "portfolio_reader.js", "portfolio_questions.json",
                         "portfolio_expectations.json", "portfolio_check.py"):
                shutil.copy2(ds.BASE / name, base / name)
            demo = base / ".local/portfolio-demo-v3"
            portfolio_demo.create(demo, base / "portfolio.json")
            orig = batch.run_case
            def mutate(row, node):
                pair = orig(row, node)
                if row["project"] == "templates":
                    (demo / "templates/app/guide.md").write_text("late edit")
                return pair
            with patch.object(batch, "BASE", base), patch.object(batch, "run_case", mutate):
                self.assertEqual(batch.check()["verdict"], "STALE")

    def test_invisible_dependency(self):
        f = self.fixture()
        f.prepare({"guide.md": "\ufeff \u200b\n"})
        f.bind("guide.md", "markdown")
        f.freeze()
        f.check("EMPTY_DEPENDENCY")

    def test_deleted_index_target_is_not_an_external_input(self):
        f = self.fixture()
        f.prepare({"guide.md": "[open](part.md)", "part.md": "# Topic"})
        ds.git(f.repo, "rm", "--cached", "--", "part.md")
        (f.repo / ".git/info/exclude").write_text("part.md\n")
        f.plan["changes"] = [dict(repo="app", path="part.md", purposes=["spec"])]
        for name in ("guide.md", "part.md"):
            f.bind(name)
        f.freeze()
        self.assertEqual(f.check("BROKEN_REFERENCE")["issues"][0]["layer"], "staged")

    def test_restored_branch_drift(self):
        f = self.fixture()
        f.prepare()
        f.freeze()
        restore = recovery.restore
        def drift(bundle, empty):
            result = restore(bundle, empty)
            ds.git(empty / "sample/app", "branch", "-m", "other")
            return result
        with patch.object(recovery, "restore", drift), self.assertRaisesRegex(ValueError, "branch"):
            recovery.rehearse(f.registry, "templates", "T-01")

    def test_permission_failure_identifies_relative_file(self):
        f = self.fixture()
        f.prepare()
        f.freeze()
        path = f.repo / "guide.md"
        original_mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(0)
        try:
            with self.assertRaisesRegex(PermissionError, "app/guide.md") as error:
                impact.query(f.registry, "templates", "T-01")
            self.assertNotIn(str(ds.BASE), str(error.exception))
        finally:
            path.chmod(original_mode)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), original_mode)
        f.check()

    def test_invisible_verification_is_not_current_evidence(self):
        f = self.fixture()
        f.prepare()
        portfolio_demo.add_receipt(f.base / "samples", f.registry, "templates", "T-01", "PASS")
        data = json.loads(f.selected.record.read_bytes())
        proof = f.selected.record.parent / "test.log"
        proof.write_text("\u2800 \ufe0f")
        data["verification"]["evidence_sha256"] = recovery.sha(proof.read_bytes())
        f.selected.record.write_text(json.dumps(data))
        check = f.selected.read()["verification"]
        self.assertEqual((check["applicability"], check["evidence_status"]), ("UNKNOWN", "EMPTY"))

    def test_pinned_ignored_markdown_has_staged_dependencies_too(self):
        f = self.fixture()
        f.prepare({"rules.md": "# Topic\n", ".gitignore": "manual.md\n"})
        (f.repo / "manual.md").write_text("[rule](rules.md#topic)")
        path = f.repo / "rules.md"
        path.write_text("# Different")
        ds.git(f.repo, "add", "--", path.name)
        path.write_text("# Topic\n")
        for name in ("rules.md", "manual.md"):
            f.bind(name, "markdown")
        f.plan["changes"] = [dict(repo="app", path=path.name, purposes=["spec"])]
        f.freeze()
        gap = f.check("MISSING_ANCHOR")["issues"][0]
        self.assertEqual((gap["layer"], gap["source"]), ("staged", "manual.md"))

    def test_staged_invisible_change_even_with_good_disk(self):
        f = self.fixture()
        f.prepare()
        path = f.repo / "guide.md"
        path.write_text("\ufeff\u200b")
        ds.git(f.repo, "add", "--", path.name)
        path.write_text("# Query\n")
        f.plan["changes"] = [dict(repo="app", path=path.name, purposes=["spec"])]
        f.freeze()
        self.assertEqual(f.check("EMPTY_MARKDOWN")["issues"][0]["layer"], "staged")

    def test_denied_directory_cannot_be_omitted_from_git_scan(self):
        f = self.fixture()
        f.prepare()
        folder = f.repo / "private-input"
        folder.mkdir()
        (folder / "file").write_text("demo")
        original_mode = stat.S_IMODE(folder.stat().st_mode)
        folder.chmod(0)
        try:
            with self.assertRaisesRegex(PermissionError, "app"):
                f.selected.read()
        finally:
            folder.chmod(original_mode)
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), original_mode)
        self.assertEqual(f.selected.read()["workspace"]["coverage"]["untracked"], 1)

    def test_replay_interruption_and_repair_do_not_change_authority(self):
        f = self.fixture()
        f.prepare({"guide.md": "[read](target.md#item)", "target.md": "# Item"})
        for name in ("guide.md", "target.md"):
            f.bind(name, "markdown")
        portfolio_demo.add_receipt(f.base / "samples", f.registry, "templates", "T-01",
                                   "PASS", decision=("PAUSED", "pause"))
        f.freeze()
        clean = handoff.query(f.registry, "templates", "T-01")
        with patch.object(recovery, "replay", side_effect=InterruptedError), self.assertRaises(
                InterruptedError):
            recovery.rehearse(f.registry, "templates", "T-01")
        self.assertEqual(clean, handoff.query(f.registry, "templates", "T-01"))
        (f.repo / "target.md").write_text("\u3164")
        broken = handoff.query(f.registry, "templates", "T-01")
        self.assertTrue({"EMPTY_DEPENDENCY", "MISSING_ANCHOR", "STALE_EVIDENCE"}
                        <= {g["code"] for g in broken["issues"]})
        for text, expected in (("\u3164", "BLOCKED"), ("# Item", "PASS")):
            (f.repo / "target.md").write_text(text)
            proof = recovery.rehearse(f.registry, "templates", "T-01")
            self.assertEqual((proof["reproduction"], proof["strict"], proof["decision"],
                              proof["release"]), ("MATCH", expected, "PAUSED", "UNKNOWN"))
        self.assertEqual(clean, handoff.query(f.registry, "templates", "T-01"))
    def test_disjoint_live_versions_never_jointly_pass(self):
        with tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-") as tmp:
            base = Path(tmp)
            for name in ("devstatus.py", "project-status", "portfolio.py", "portfolio.json",
                         "portfolio_reader.js", "portfolio_questions.json",
                         "portfolio_expectations.json", "portfolio_check.py"):
                shutil.copy2(ds.BASE / name, base / name)
            demo = base / ".local/portfolio-demo-v3"
            portfolio_demo.create(demo, base / "portfolio.json")
            files = [demo / "reports/app/export.py", demo / "templates/app/guide.md"]
            good = [p.read_bytes() for p in files]
            # Invalidate the previous answer *before* making the next one valid.
            def switch(i):
                files[1-i].write_bytes([b"VERSION = 1\n", b"stale"][1-i])
                files[i].write_bytes(good[i])
                self.assertNotEqual(tuple(p.read_bytes() for p in files), tuple(good))
            switch(0)
            original = subprocess.check_output
            def flip(command, **kwargs):
                if command[0] == base / "project-status":
                    switch(int(command[1] == "templates"))
                return original(command, **kwargs)
            with patch.object(batch, "BASE", base), patch.object(subprocess, "check_output", flip):
                report = batch.check()
            self.assertEqual(report["batch"]["start_sha256"], report["batch"]["end_sha256"])
            self.assertTrue(all(r["verdict"] == "PASS" for pair in report["cases"].values()
                                for r in pair.values()))
            self.assertEqual(report["verdict"], "UNCONFIRMED")
            for pair in report["cases"].values():
                for read in pair.values():
                    self.assertLessEqual(read["started_at"], read["ended_at"])

    def test_invisible_and_ambiguous_decision_fields(self):
        f = test_documents.DocumentTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        source = f.folder / f.catalog["decisions"][1]["source"]["path"]
        old = json.loads(source.read_bytes())
        for key in ("by", "quote", "reason"):
            for raw in (" ", "\ufeff", "\u0301", "\u2800", "\u3164", "\u202e", "abc\u202etxt"):
                f.event(1, **{key: raw})
                with self.subTest(field=key, raw=raw):
                    row = f.query("spec")["purposes"]["spec"]
                    self.assertIsNone(row["current"])
                    self.assertIn(key, row["issues"][0]["fields"])
                    suspect = row["decisions"][1]
                    self.assertEqual((suspect["kind"], suspect["reported_kind"], suspect[key]),
                                     ("UNCONFIRMED", "ADOPT", raw))
                    self.assertEqual(json.loads(source.read_bytes())[key], raw)
            f.event(1, **{key: old[key]})
            self.assertEqual(f.query("spec")["purposes"]["spec"]["current"], "v2")

    def test_ignored_permission_attribution_and_repair(self):
        f = self.fixture()
        f.prepare({".gitignore": "input.tsv\n"})
        path = f.repo / "input.tsv"
        path.write_text("A")
        path.chmod(0o644)
        f.bind(path.name)
        f.freeze()
        f.check()
        path.chmod(0o600)
        row = f.check("STALE_EVIDENCE")
        self.assertIn("app/input.tsv 0o600", impact.summary(row))
        self.assertNotIn("0o644", impact.summary(row))
        path.chmod(0o644)
        f.check()

    def test_post_replay_index_drift(self):
        f = self.fixture()
        f.prepare()
        f.freeze()
        original = recovery.replay
        def change(registry, scope):
            result = original(registry, scope)
            ds.git(registry.parent / "sample/app", "update-index", "--chmod=+x", "guide.md")
            return result
        with patch.object(recovery, "replay", change), self.assertRaisesRegex(ValueError, "index"):
            recovery.rehearse(f.registry, "templates", "T-01")
        self.assertEqual(recovery.rehearse(f.registry, "templates", "T-01")["strict"], "PASS")
    def test_frozen_scope_rejects_mixed_versions_and_recovers(self):
        original = batch.frozen_inputs()
        with patch.object(batch, "run_case", side_effect=AssertionError("live query")):
            control = batch.check_frozen()
        self.assertEqual((control["joint"], control["mode"]), ("PASS", "FROZEN"))
        for key in ("portfolio_questions.json", "portfolio_reader.js", "portfolio.json",
                    "portfolio_expectations.json", "records", "repos"):
            data = json.loads(original)
            if key == "records":
                data[key]["templates"]["test.log"] = "changed"
            elif key == "repos":
                data[key]["reports"]["app"][1]["export.py"][1] = "other bytes"
            else:
                data[key] += " "
            modified = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
            with self.subTest(key=key), patch.object(batch, "frozen_inputs", return_value=modified):
                with self.assertRaisesRegex(ValueError, "frozen batch"):
                    batch.check_frozen()
        self.assertEqual(batch.check_frozen()["joint"], "PASS")

    def test_body_visibility_safe_display_and_repair(self):
        f = test_documents.DocumentTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        revision = f.catalog["revisions"][1]
        path = f.folder / revision["source"]["path"]
        original = path.read_bytes()
        for text, status in ((" ", "EMPTY"), ("\u200d", "EMPTY"), ("\u0301", "EMPTY"),
                             ("\u2800", "EMPTY"), ("\u3164", "EMPTY"), ("\u202e", "EMPTY"),
                             ("1\u202etxt", "MANUAL_REVIEW"),
                             ("Cafe\u0301 UTF-8 क्\u200dष", "MATCH"), (original.decode(), "MATCH")):
            path.write_bytes(text.encode())
            revision["source"]["sha256"] = recovery.sha(path.read_bytes())
            f.event(1, revision_sha256=ds.digest(revision))
            view = f.query("spec")
            spec = view["purposes"]["spec"]
            self.assertEqual(spec["revisions"][1]["integrity"], status)
            self.assertEqual(spec["current"], "v2" if status == "MATCH" else None)
            self.assertEqual(path.read_bytes(), text.encode())
            self.assertNotIn("\u202e", documents.summary(view))

    def test_fixed_source_requires_layer_specific_link_audit(self):
        f = self.fixture()
        f.prepare({"rules.md": "# Alpha", ".gitignore": "manual.md\nprivate.md\n"})
        source = f.repo / "manual.md"
        source.write_text("[rule](rules.md#Alpha)")
        target = f.repo / "rules.md"
        for name in ("manual.md", "rules.md"):
            f.bind(name, "markdown")
        f.freeze()
        f.check()
        target.write_text("# Beta")
        ds.git(f.repo, "add", "--", target.name)
        target.write_text("# Alpha")
        f.plan["changes"] = [dict(repo="app", path=target.name, purposes=["spec"])]
        f.freeze()
        report = f.check("MISSING_ANCHOR")
        self.assertEqual({(r["layer"], r["status"], r["source"], r["path"], r["anchor"],
                           r["purpose"]) for r in report["references"]},
                         {(layer, status, "manual.md", "rules.md", "alpha", "spec")
                          for layer, status in (("staged", "MISSING_ANCHOR"), ("worktree", "MATCH"))})
        hidden = f.repo / "private.md"
        hidden.write_text("not a registered target")
        reader = ds.reader
        def guarded(path, *args, **kwargs):
            self.assertNotEqual(path, hidden)
            return reader(path, *args, **kwargs)
        with patch.object(ds, "reader", guarded):
            for ref, issue in (("private.md", "UNDECLARED_REFERENCE"), ("../other", "INVALID_LINK")):
                source.write_text("[rule](" + ref + ")")
                f.plan["dependencies"][0]["sha256"] = recovery.sha(source.read_bytes())
                f.freeze()
                blocked = f.check(issue, issue)
                self.assertEqual({r["layer"] for r in blocked["references"]}, {"worktree", "staged"})
        source.write_text("[rule](rules.md#Alpha)")
        f.plan["dependencies"][0]["sha256"] = recovery.sha(source.read_bytes())
        target.write_text("# Alpha\n")
        ds.git(f.repo, "add", "--", target.name)
        f.plan["dependencies"][1]["sha256"] = recovery.sha(target.read_bytes())
        f.freeze()
        self.assertEqual([r["status"] for r in f.check()["references"]], ["MATCH", "MATCH"])

    def test_detached_and_unborn_restored_state(self):
        for unborn in (False, True):
            f = self.fixture()
            f.prepare({} if unborn else {"file": "x"})
            if not unborn:
                ds.git(f.repo, "checkout", "--detach", "-q")
            (f.repo / "notes").write_text("untracked")
            f.plan["changes"] = [dict(repo="app", path="notes", purposes=["spec"])]
            f.freeze()
            proof = recovery.rehearse(f.registry, "templates", "T-01")
            before = proof["restored_before"]
            self.assertEqual(before, proof["restored_after"])
            self.assertEqual(before["app"]["head"] is None, unborn)
            self.assertEqual(before["app"]["branch"] is None, not unborn)
            self.assertEqual(before["app"]["index_sha256"],
                             recovery.sha(ds.git(f.repo, "ls-files", "--stage", "-z")))

    def test_post_replay_branch_or_head_drift(self):
        f = self.fixture()
        f.prepare()
        f.freeze()
        original = recovery.replay
        for kind in ("branch", "HEAD"):
            def change(registry, scope):
                result = original(registry, scope)
                repo = registry.parent / "sample/app"
                if kind == "branch":
                    ds.git(repo, "branch", "-m", "other")
                else:
                    ds.git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                           "commit", "--allow-empty", "-qm", "same tree")
                return result
            with patch.object(recovery, "replay", change), self.assertRaisesRegex(ValueError, kind):
                recovery.rehearse(f.registry, "templates", "T-01")
        self.assertEqual(recovery.rehearse(f.registry, "templates", "T-01")["strict"], "PASS")

    def test_same_task_switch_fill_checks_then_resume(self):
        f = test_handoff.HandoffTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.reports()
        task = "T-01"
        root = f.base / "fixtures"
        portfolio_demo.init_repo(root / "templates/app", {"guide.md": "template"})
        portfolio_demo.add_receipt(root, f.registry, "templates", task, "PASS")
        test_handoff.documents_demo.create(f.registry, "templates", task)
        for project in ("reports", "templates"):
            impact_demo.create(f.registry, project)
        for project, expected in (("reports", "BLOCKED"), ("templates", "PASS"), ("reports", "BLOCKED")):
            view = handoff.query(f.registry, project, task)
            self.assertEqual(view["checks"]["report"]["verdict"], expected)
            if project == "reports":
                self.assertEqual([i["test"] for i in view["issues"] if i["code"] == "MISSING_TEST"],
                                 ["original", "one-decision"])
                self.assertEqual(view["control"]["state"], "PAUSED")
        folder = f.root / "checks" / task
        selected = portfolio.select(f.config, f.base, "reports", task)
        for decision in ("PAUSED", "RESUMED"):
            if decision == "RESUMED":
                record = json.loads(selected.record.read_bytes())
                record["decision"].update(state=decision, id="resume")
                selected.record.write_text(json.dumps(record))
                self.assertIn("STALE_EVIDENCE", [i["code"] for i in impact.inspect(selected)["issues"]])
            start = impact.inspect(selected)
            a = portfolio.query(f.registry, "reports", task)
            b = documents.query(f.registry, "reports", task)
            results = [dict(test=k, outcome="PASS" if fn(a, b) else "FAIL")
                       for k, fn in impact_demo.CHECKS.items()]
            self.assertEqual(len(results), 10)
            proof = json.loads((folder / "results.json").read_bytes())
            proof.update(input_sha256=start["input_sha256"], tested_at=batch.now(), results=results,
                         end_input_sha256=impact.inspect(selected)["input_sha256"])
            path = folder / "results.json"
            path.write_text(json.dumps(proof))
            (folder / "receipt.json").write_text(json.dumps(dict(scope=proof["scope"],
                evidence_sha256=recovery.sha(path.read_bytes()))))
            confirmed = recovery.rehearse(f.registry, "reports", task)
            self.assertEqual((confirmed["decision"], confirmed["strict"], confirmed["release"]),
                             (decision, "PASS", "UNKNOWN"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
