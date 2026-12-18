"""Offline acceptance tests for the project portfolio."""
from contextlib import contextmanager
import json
import hashlib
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
import portfolio
import portfolio_check
import portfolio_demo


class PortfolioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = ds.BASE / ".local"
        parent.mkdir(exist_ok=True)
        cls.tmp = tempfile.TemporaryDirectory(prefix="portfolio-test-", dir=parent)
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.seed = Path(cls.tmp.name) / "seed"
        cls.seed.mkdir()
        config = json.loads((ds.BASE / "portfolio.json").read_text())
        for name, project in config["projects"].items():
            project["root"] = "demo/" + name
        registry = cls.seed / "portfolio.json"
        registry.write_text(json.dumps(config))
        portfolio_demo.create(cls.seed / "demo", registry)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=self.tmp.name)
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        shutil.copytree(self.seed, self.base, dirs_exist_ok=True)
        self.registry = self.base / "portfolio.json"

    def query(self, project="reports", change="T-01"):
        return portfolio.query(self.registry, project, change)

    def config(self, update):
        data = json.loads(self.registry.read_text())
        update(data["projects"])
        self.registry.write_text(json.dumps(data))

    def test_relative_display_and_search_only_ancestors(self):
        op = os.open
        def limited(path, *args, **kwargs):
            if Path(path) in ds.BASE.parents:
                raise PermissionError("restricted parent")
            return op(path, *args, **kwargs)
        with patch.object(os, "open", side_effect=limited):
            answer = self.query()
        self.assertNotIn(str(ds.BASE), json.dumps(answer))
        self.assertEqual(answer["source"]["path"], "records/T-01.json")
        self.assertIn("PAUSED", portfolio.summary(answer))

    def test_same_task_different_projects_and_second_repo(self):
        a, b = self.query(), self.query("templates")
        self.assertEqual(a["verification"]["applicability"], "STALE")
        self.assertEqual(a["decision"]["state"], "PAUSED")
        self.assertEqual(b["verification"]["applicability"], "MATCH")
        self.assertEqual(b["decision"]["state"], "RESUMED")
        self.assertEqual({r["id"] for r in a["workspace"]["repositories"]}, {"app", "spec"})
        self.assertEqual(len(b["workspace"]["repositories"]), 1)
        self.assertEqual(a["runtime"]["live"], "UNKNOWN")
        self.assertNotEqual(a["workspace"]["input_sha256"], b["workspace"]["input_sha256"])

    def test_every_project_has_separate_reads(self):
        original = ds.reader
        @contextmanager
        def track(path, *args, **kwargs):
            with original(path, *args, **kwargs) as result:
                seen.add(path)
                yield result
        for project, task in portfolio_check.CASES.values():
            seen = set()
            root = self.base / "demo" / project
            with self.subTest(project=project), patch.object(ds, "reader", track):
                answer = self.query(project, task)
                self.assertIn(self.registry, seen)
                seen.remove(self.registry)
                self.assertTrue(seen)
                self.assertTrue(all(root in p.parents and "private" not in p.parts for p in seen))
                if project != "lab":
                    self.assertIn(root / "records/test.log", seen)
                    self.assertIn(root / "records" / (task + ".json"), seen)
                for other, _ in portfolio_check.CASES.values():
                    if other != project:
                        self.assertNotIn(str(root.parent / other), json.dumps(answer))

    def test_unknown_selection_and_cross_project_root_rejected(self):
        with self.assertRaises(KeyError):
            self.query("unknown")
        with self.assertRaises(KeyError):
            self.query(change="unknown")
        self.config(lambda p: p["reports"]["repositories"]["app"].update(root="../templates/app"))
        with self.assertRaisesRegex(ValueError, "outside project"):
            self.query()

    def test_overlapping_roots_rejected(self):
        self.config(lambda p: p["templates"].update(root="demo/reports/nested"))
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.query()

    def test_denied_git_input_rejected_before_hashing(self):
        repo = self.base / "demo/reports/app"
        self.config(lambda p: p["reports"].update(deny=["app/secret"]))
        (repo / "secret").write_text("synthetic secret")
        with patch.object(ds, "fingerprint", side_effect=AssertionError("read before denial")):
            with self.assertRaisesRegex(ValueError, "outside project"):
                self.query()

    def test_symlink_and_hardlink_rejected(self):
        repo = self.base / "demo/reports/app"
        link = repo / "linked"
        other = self.base / "demo/templates/private/marker.txt"
        link.symlink_to(other)
        with self.assertRaises(ValueError):
            self.query()
        link.unlink()
        os.link(other, link)
        with self.assertRaisesRegex(ValueError, "linked"):
            self.query()

    def test_wrong_receipt_and_evidence_escape_rejected(self):
        record = self.base / "demo/reports/records/T-01.json"
        data = json.loads(record.read_text())
        data["project"] = "templates"
        record.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "scope mismatch"):
            self.query()
        data["project"] = "reports"
        data["verification"]["evidence"] = "../../templates/records/test.log"
        record.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "invalid evidence path"):
            self.query()

    def test_missing_evidence_and_changed_project_are_reported(self):
        root = self.base / "demo/reports"
        (root / "records/test.log").unlink()
        self.assertEqual(self.query()["verification"]["applicability"], "UNKNOWN")
        before = self.query("templates")["workspace"]["input_sha256"]
        (root / "app/export.py").write_text("VERSION = 3\n")
        self.assertEqual(self.query("templates")["workspace"]["input_sha256"], before)

    def test_scope_must_not_fall_back_to_workspace(self):
        for value in (None, [], "guide.md", [""], ["../test"]):
            with self.subTest(scope=value):
                self.config(lambda p: p["templates"]["changes"]["T-01"].update(scope={"app": value}))
                with self.assertRaises(ValueError):
                    self.query("templates")

    def test_target_change_invalidates_prior_verification(self):
        self.config(lambda p: p["templates"]["changes"]["T-01"].update(target="new-host"))
        self.assertEqual(self.query("templates")["verification"]["applicability"], "STALE")
        self.config(lambda p: p["templates"]["changes"]["T-01"].update(target="https://invalid"))
        with patch.object(ds, "git", side_effect=AssertionError("unexpected Git access")):
            with self.assertRaises(ValueError):
                self.query("templates")

    def test_new_file_after_enumeration_is_still_guarded(self):
        self.config(lambda p: p["templates"].update(deny=["app/secret"]))
        original = ds.snapshot
        def appeared(*args, **kwargs):
            (self.base / "demo/templates/app/secret").write_text("forbidden")
            return original(*args, **kwargs)
        with patch.object(ds, "snapshot", side_effect=appeared), patch.object(
                ds, "fingerprint", side_effect=AssertionError("read before denial")):
            with self.assertRaisesRegex(ValueError, "outside project"):
                self.query("templates")

    def test_case_alias_and_normalization(self):
        repo = self.base / "demo/templates/app"
        (repo / "café").write_text("forbidden")
        self.config(lambda p: p["templates"].update(deny=["APP/CAFE\u0301"]))
        with self.assertRaisesRegex(ValueError, "outside project"):
            self.query("templates")

    def test_receipt_or_evidence_replaced_during_read(self):
        root = self.base / "demo/templates/records"
        original = ds.observations
        for name in ("T-01.json", "test.log"):
            path = root / name
            old = path.read_bytes()
            def replace(*args, **kwargs):
                result = original(*args, **kwargs)
                path.write_bytes(old.replace(b"RESUMED", b"PAUSED") + b" ")
                return result
            with self.subTest(name=name), patch.object(ds, "observations", side_effect=replace):
                with self.assertRaisesRegex(ValueError, "changed during query"):
                    self.query("templates")
            path.write_bytes(old)

    def test_changed_receipt_cannot_redirect_to_denied_evidence(self):
        self.config(lambda p: p["templates"].update(deny=["records/blocked.log"]))
        root = self.base / "demo/templates/records"
        (root / "blocked.log").write_text("forbidden")
        original = ds.observations
        def replace(*args, **kwargs):
            path = root / "T-01.json"
            path.write_text(path.read_text().replace("test.log", "blocked.log"))
            return original(*args, **kwargs)
        with patch.object(ds, "observations", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "outside project"):
                self.query("templates")

    def test_nested_or_aliased_roots(self):
        self.config(lambda p: p["reports"]["repositories"]["app"].update(root="SPEC/child"))
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.query()
        self.config(lambda p: p["templates"].update(root="demo/REPORTS"))
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.query()

    def test_manuals_partial_task_failed_test_and_unicode_paths(self):
        docs = self.base / "demo/manuals/Guides 1"
        first = self.query("manuals", "DOC-9")
        self.assertEqual(first["workspace"]["coverage"]["task"], "PARTIAL")
        self.assertEqual(first["verification"]["verdict"], "FAIL")
        self.assertFalse(portfolio_check.interpret(first)["verification"]["usable_pass"])
        (docs / "notes.txt").write_text("changed out of scope")
        second = self.query("manuals", "DOC-9")
        self.assertEqual(second["verification"]["applicability"], "MATCH")
        self.assertNotEqual(first["workspace"]["input_sha256"], second["workspace"]["input_sha256"])
        (docs / "docs/new\nchapter.md").write_text("new in scope")
        self.assertEqual(self.query("manuals", "DOC-9")["verification"]["applicability"], "STALE")

    def test_lab_unborn_head_missing_receipt_and_empty_repository(self):
        root = self.base / "demo/lab"
        first = self.query("lab", "NEW-7")
        self.assertIsNone(first["workspace"]["repositories"][0]["head_sha"])
        self.assertEqual(first["verification"], {"verdict": "MISSING", "applicability": "UNKNOWN"})
        self.assertEqual(first["decision"]["state"], "UNKNOWN")
        self.assertFalse((root / "records").exists())
        (root / "drafts/guide.md").unlink()
        empty = self.query("lab", "NEW-7")
        self.assertEqual(empty["workspace"]["coverage"]["files"], 0)
        self.assertNotEqual(first["workspace"]["input_sha256"], empty["workspace"]["input_sha256"])

    def test_reports_pause_survives_restoring_second_repository(self):
        other = self.query("templates")
        (self.base / "demo/reports/app/export.py").write_text("VERSION = 1\n")
        restored = self.query()
        self.assertEqual(restored["verification"]["applicability"], "MATCH")
        self.assertEqual(restored["decision"]["state"], "PAUSED")
        self.assertEqual(restored["access"]["actions"], [])
        self.assertEqual(self.query("templates"), other)

    def test_templates_receipt_can_never_grant_actions(self):
        path = self.base / "demo/templates/records/T-01.json"
        data = json.loads(path.read_text())
        self.assertEqual(self.query("templates")["access"], {"role": "reader", "actions": []})
        data["decision"]["actions"] = ["publish"]
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "invalid decision"):
            self.query("templates")

    def test_git_config_link_or_external_gitdir_before_git(self):
        root = self.base / "demo"
        git = root / "lab/drafts/.git"
        config = git / "config"
        config.unlink()
        config.symlink_to(root / "templates/app/.git/config")
        with patch.object(ds, "git", side_effect=AssertionError("Git launched")):
            with self.assertRaisesRegex(ValueError, "linked"):
                self.query("lab", "NEW-7")
            git.rename(git.with_name(".oldgit"))
            git.write_text("gitdir: ../../templates/app/.git\n")
            with self.assertRaisesRegex(ValueError, "outside project"):
                self.query("lab", "NEW-7")

    def test_ambiguous_path_and_duplicate_json_keys(self):
        self.config(lambda p: p["lab"].update(root="demo/manuals/../lab"))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.query("lab", "NEW-7")
        self.registry.write_text('{"projects":{},"projects":{}}')
        with self.assertRaisesRegex(ValueError, "duplicate JSON"):
            self.query()

    def test_path_replaced_with_hardlink_between_stat_and_open(self):
        target = self.base / "demo/templates/app/guide.md"
        other = self.base / "demo/reports/private/marker.txt"
        original = os.open
        def replace(name, *args, **kwargs):
            if name == "guide.md":
                target.unlink()
                os.link(other, target)
            return original(name, *args, **kwargs)
        with patch.object(os, "open", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "replaced before read"):
                self.query("templates")

    def test_symlink_in_parent_and_non_regular_inputs(self):
        root = self.base / "demo/templates"
        (root / "records").rename(root / "saved")
        (root / "records").symlink_to(self.base / "demo/reports/records")
        with self.assertRaisesRegex(ValueError, "linked"):
            self.query("templates")
        (root / "records").unlink()
        (root / "saved").rename(root / "records")
        log = root / "records/test.log"
        log.unlink()
        os.mkfifo(log)
        with self.assertRaisesRegex(ValueError, "invalid evidence"):
            self.query("templates")

    def test_wrong_runtime_target_rejected_before_evidence(self):
        path = self.base / "demo/templates/records/T-01.json"
        row = json.loads(path.read_text())
        row["runtime"] = {"target": "reports-local", "evidence": "blocked.log"}
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, "target mismatch"):
            self.query("templates")

    def test_real_cli_from_empty_cwd_ignores_environment_and_refuses_action(self):
        for file in ("devstatus.py", "portfolio.py", "project-status"):
            shutil.copy2(ds.BASE / file, self.base / file)
        cwd = self.base / "empty"
        cwd.mkdir()
        env = dict(os.environ, GIT_DIR=str(self.base / "demo/reports/app/.git"),
                   GIT_WORK_TREE=str(cwd), GIT_CONFIG_COUNT="invalid", PYTHONPATH=str(cwd))
        for args, code in [(("templates", "T-01"), 0), (("templates",), 2),
                           (("lab", "T-01"), 2), (("templates", "T-01", "publish"), 2)]:
            with self.subTest(args=args):
                result = subprocess.run([self.base / "project-status", *args], env=env, cwd=cwd,
                                        capture_output=True, timeout=15)
                self.assertEqual(result.returncode, code, result.stderr)
                row = json.loads(result.stdout)
                if code:
                    self.assertEqual(set(row), {"schema", "error"})
                else:
                    self.assertEqual(row, self.query("templates"))
                self.assertEqual(list(cwd.iterdir()), [])

    def test_late_registry_edit_rejected(self):
        original = portfolio.Selection.read
        def edit(selection):
            row = original(selection)
            self.config(lambda p: p["lab"]["changes"]["NEW-7"].update(target="lab-replaced"))
            return row
        with patch.object(portfolio.Selection, "read", edit):
            with self.assertRaisesRegex(ValueError, "registry changed"):
                self.query("lab", "NEW-7")

    def test_demo_refuses_to_overwrite(self):
        before = self.query("templates")
        with self.assertRaises(FileExistsError):
            portfolio_demo.create(self.base / "demo", self.registry)
        self.assertEqual(before, self.query("templates"))

    def test_dangling_evidence_parent_and_alias_of_receipt(self):
        folder = self.base / "demo/templates/records"
        path = folder / "T-01.json"
        row = json.loads(path.read_text())
        (folder / "alias").symlink_to(self.base / "demo/reports/private")
        row["verification"]["evidence"] = "alias/missing.log"
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, "linked"):
            self.query("templates")
        row["verification"]["evidence"] = path.name
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, "circular"):
            self.query("templates")

    def test_non_demo_id_and_renamed_repository(self):
        root = self.base / "demo/lab"
        (root / "drafts").rename(root / "uncommitted documents")
        def rename(projects):
            project = projects["research-8"] = projects.pop("lab")
            project["repositories"]["trial"]["root"] = "uncommitted documents"
            project["changes"]["IDEA-42"] = project["changes"].pop("NEW-7")
        self.config(rename)
        row = self.query("research-8", "IDEA-42")
        self.assertEqual(row["project"], "research-8")
        self.assertEqual(row["workspace"]["coverage"]["untracked"], 1)

    def test_historical_observation_does_not_establish_live_version(self):
        path = self.base / "demo/templates/records/T-01.json"
        row = json.loads(path.read_text())
        prior = row["verification"]
        row["runtime"] = {k: prior[k] for k in ("scope", "input_sha256", "evidence", "evidence_sha256")}
        row["runtime"].update(target="templates-local", observed_at=prior["tested_at"],
                              build_sha256="1" * 64)
        path.write_text(json.dumps(row))
        runtime = self.query("templates")["runtime"]
        self.assertEqual(runtime["last_observation"]["applicability"], "MATCH")
        self.assertEqual(runtime["live"], "UNKNOWN")


class OfflineCheckTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js reader not installed")
    def test_clean_install_read_only_and_tampered_corpus(self):
        with tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-") as tmp:
            base = Path(tmp)
            for name in ("devstatus.py", "project-status", "portfolio.py", "portfolio_demo.py",
                         "portfolio.json", "portfolio_check.py", "portfolio_reader.js",
                         "portfolio_questions.json", "portfolio_expectations.json"):
                shutil.copy2(ds.BASE / name, base / name)
            def run(script, code):
                proc = subprocess.run([sys.executable, "-IB", base / script], cwd=base,
                                      capture_output=True, text=True, timeout=40)
                self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
                return proc.stdout

            def inventory():
                return {str(p.relative_to(base)): (p.stat().st_mode, p.stat().st_mtime_ns,
                        hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
                        for p in base.rglob("*")}

            run("portfolio_demo.py", 0)
            before = inventory()
            report = json.loads(run("portfolio_check.py", 2))
            self.assertEqual(inventory(), before)
            self.assertEqual(report["verdict"], "UNCONFIRMED")
            self.assertEqual(report["joint"], "UNCONFIRMED")
            self.assertEqual(report["real_clients"], "NOT_RUN")
            for case in portfolio_check.CASES:
                pair = report["cases"][case]
                self.assertEqual(pair["python"]["score"], 4)
                self.assertEqual(pair["node"]["score"], 4)
                self.assertEqual(pair["python"]["status_sha256"], pair["node"]["status_sha256"])
            guide = base / ".local/portfolio-demo-v3/templates/app/guide.md"
            guide.write_text("changed without re-verification")
            report = json.loads(run("portfolio_check.py", 1))
            self.assertEqual(report["verdict"], "FAIL")
            self.assertEqual(report["cases"]["Q2"]["node"]["missed"], ["verification"])
            for name in ("portfolio_questions.json", "portfolio_expectations.json"):
                path = base / name
                data = json.loads(path.read_text())
                del data["Q2"]
                path.write_text(json.dumps(data))
            self.assertEqual(json.loads(run("portfolio_check.py", 2))["verdict"], "HARNESS_ERROR")

    def test_empty_swapped_or_missing_question_never_passes(self):
        questions = json.loads((ds.BASE / "portfolio_questions.json").read_text())
        rows = portfolio_check.cases()
        for fault in ("missing", "empty", "swap", "duplicate-case", "group"):
            q, cases = dict(questions), json.loads(json.dumps(rows))
            if fault == "missing":
                del q["Q2"], cases["Q2"]
            elif fault == "empty":
                q["Q1"] = " "
            elif fault == "swap":
                q["Q1"], q["Q2"] = q["Q2"], q["Q1"]
            elif fault == "duplicate-case":
                cases["Q1"]["project"] = "templates"
            else:
                del cases["Q1"]["expected"]["decision"]
            with self.subTest(fault=fault), patch.object(ds, "load", side_effect=[(q, ""), (cases, "")]):
                with self.assertRaises(ValueError):
                    portfolio_check.cases()

    def test_different_registries_between_pairs_cannot_pass(self):
        revision = portfolio_check.inputs()["portfolio.json"]
        def pair(sha):
            answer = dict(verdict="PASS", registry_sha256=sha, status_sha256=sha)
            return {"python": answer, "node": answer}
        mixed = [pair(revision), pair("a" * 64), pair(revision), pair(revision)]
        with patch.object(portfolio_check, "run_case", side_effect=mixed):
            self.assertEqual(portfolio_check.check()["verdict"], "STALE")

    def test_unexpected_fields_and_duplicate_keys_are_harness_errors(self):
        rows = portfolio_check.cases()
        qs = json.loads((ds.BASE / "portfolio_questions.json").read_text())
        rows["Q1"]["extra"] = True
        with patch.object(ds, "load", side_effect=[(qs, ""), (rows, "")]):
            with self.assertRaisesRegex(ValueError, "invalid case fields"):
                portfolio_check.cases()
        with patch.object(subprocess, "check_output", return_value=b'{"key":1,"key":2}'):
            r = portfolio_check.run_case(rows["Q1"], "node")
            for answer in r.values():
                self.assertEqual(answer["verdict"], "HARNESS_ERROR")
                self.assertIn("duplicate JSON", answer["error"])

    def test_every_three_of_four_is_failure(self):
        expected = portfolio_check.cases()["Q2"]["expected"]
        for key in expected:
            with self.subTest(key=key):
                result = portfolio_check.score({**expected, key: {}}, expected)
                self.assertEqual(result, {"score": 3, "verdict": "FAIL", "missed": [key]})
        with self.assertRaises(ValueError):
            portfolio_check.score({}, expected)

    def test_missing_node_and_reader_failure(self):
        with patch.object(shutil, "which", return_value=None), patch.object(
                subprocess, "check_output", side_effect=subprocess.TimeoutExpired("query", 1)):
            result = portfolio_check.check()
            self.assertEqual(result["verdict"], "HARNESS_ERROR")
            for pair in result["cases"].values():
                self.assertEqual(pair["node"]["verdict"], "NOT_RUN")
                self.assertEqual(pair["python"]["verdict"], "HARNESS_ERROR")

    def test_changed_inputs_and_not_run_prevent_full_pass(self):
        one = {"verdict": "PASS", "status_sha256": "a",
               "registry_sha256": portfolio_check.inputs()["portfolio.json"]}
        for other, state in [({"verdict": "NOT_RUN"}, "NOT_RUN"),
                             (dict(one, status_sha256="b"), "STALE")]:
            snapshot = {"inputs": portfolio_check.inputs(),
                        "statuses": {key: "a" for key in portfolio_check.CASES}}
            with self.subTest(state=state), patch.object(portfolio_check, "batch_inputs",
                    return_value=snapshot), patch.object(portfolio_check, "run_case",
                    return_value={"python": one, "node": other}):
                self.assertEqual(portfolio_check.check()["verdict"], state)


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False).result
    if not result.wasSuccessful():
        sys.exit(1)
    if result.skipped or not result.testsRun:
        sys.exit("Incomplete offline verification. Check the selected tests and Node.js on PATH.")
