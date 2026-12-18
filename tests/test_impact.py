"""Offline change checks. Every write goes into a new ignored fixture below this product."""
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
import documents_demo
import impact
import impact_demo
import recovery
import portfolio
import portfolio_demo


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ImpactTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-")
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.registry = self.base / "portfolio.json"
        self.cfg = json.loads((ds.BASE / "portfolio.json").read_text())
        for name, row in self.cfg["projects"].items():
            row["root"] = "samples/" + name
        self.registry.write_text(json.dumps(self.cfg))
        self.sample = self.base / "samples/templates"
        self.repo = self.sample / "app"
        self.folder = self.sample / "checks/T-01"
        self.selected = portfolio.select(self.cfg, self.base, "templates", "T-01")
        self.scope = {**self.selected.binding, "target": self.selected.target}

    def prepare(self, files=None):
        portfolio_demo.init_repo(self.repo, files if files is not None else {"guide.md": "# Query\n"})
        documents_demo.create(self.registry, "templates", "T-01")
        self.folder.mkdir(parents=True)
        head = ds.git(self.repo, "rev-parse", "--quiet", "--verify", "HEAD", missing=True)
        self.plan = dict(schema="check-plan/1", scope=self.scope,
                         baseline={"app": head.decode().strip() if head else None},
                         documents={"spec": {"repo": "app", "version": "v1"}},
                         dependencies=[], changes=[], suite="synthetic-1",
                         tests=["check-" + str(i) for i in range(10)])

    def bind(self, path, kind="input"):
        self.plan["dependencies"].append(dict(repo="app", path=path, purpose="spec",
            kind=kind, sha256=sha((self.repo / path).read_bytes())))

    def save(self):
        (self.folder / "plan.json").write_text(json.dumps(self.plan))

    def receipt(self, result):
        raw = json.dumps(result).encode()
        (self.folder / "results.json").write_bytes(raw)
        (self.folder / "receipt.json").write_text(json.dumps(dict(
            scope=self.scope, evidence_sha256=sha(raw))))

    def freeze(self):
        self.save()
        report = impact.inspect(self.selected)
        data = dict(scope=self.scope, suite=self.plan["suite"], plan_sha256=report["plan_sha256"],
                    input_sha256=report["input_sha256"], end_input_sha256=report["input_sha256"],
                    tested_at="2026-01-02T10:15:00Z", exit=0,
                    results=[dict(test=t, outcome="PASS") for t in self.plan["tests"]])
        self.receipt(data)
        return data

    def check(self, *expected):
        report = impact.query(self.registry, "templates", "T-01")
        self.assertEqual(report["verdict"], "BLOCKED" if expected else "PASS", report["issues"])
        self.assertCountEqual([i["code"] for i in report["issues"]], expected)
        return report

    def test_unreported_edit_and_new_file_with_no_hook_then_repair(self):
        self.prepare()
        self.freeze()
        self.check()
        file = self.repo / "guide.md"
        new = self.repo / "new file\n1.txt"
        file.write_text("changed")
        new.write_text("new")
        r = self.check("UNREGISTERED_CHANGE", "UNREGISTERED_CHANGE", "STALE_EVIDENCE")
        gaps = {(i["repo"], i["path"]) for i in r["issues"] if "path" in i}
        self.assertEqual(gaps, {("app", "guide.md"), ("app", new.name)})
        self.plan["changes"] = [dict(repo=repo, path=path, purposes=["spec"])
                                for repo, path in sorted(gaps)]
        self.save()
        self.check("PLAN_CHANGED", "STALE_EVIDENCE")
        self.freeze()
        self.check()

    def test_link_and_anchor_alone_block_even_with_current_results(self):
        self.prepare({"guide.md": "[field](rules.md#column)", "rules.md": "# column\n"})
        self.bind("guide.md", "markdown")
        self.bind("rules.md", "markdown")
        self.freeze()
        self.check()
        for ref, reason in [("rules.md#wrong", "MISSING_ANCHOR"), ("wrong.md", "UNDECLARED_REFERENCE"),
                            ("../private", "INVALID_LINK"), ("%2e%2e/other", "INVALID_LINK")]:
            (self.repo / "guide.md").write_text("[details](" + ref + ")")
            self.plan["changes"] = [dict(repo="app", path="guide.md", purposes=["spec"])]
            self.plan["dependencies"][0]["sha256"] = sha((self.repo / "guide.md").read_bytes())
            self.freeze()
            report = self.check(reason)
            self.assertEqual(report["issues"][0]["link"], ref)
            self.assertTrue(report["evidence"]["matching"])
        (self.repo / "guide.md").write_text("[field](rules.md#column)")
        self.plan["changes"] = []
        self.plan["dependencies"][0]["sha256"] = sha((self.repo / "guide.md").read_bytes())
        self.freeze()
        self.check()

    def test_ignored_indirect_dependency_deleted_or_rewritten(self):
        self.prepare({"guide.md": "[next](two.md)", "two.md": "[data](sheet-Δ%201.csv)",
                      ".gitignore": "*.csv\n"})
        data = self.repo / "sheet-Δ 1.csv"
        data.write_text("a,b")
        self.bind("guide.md", "markdown")
        self.bind("two.md", "markdown")
        self.bind(data.name)
        self.freeze()
        before = self.check()
        self.assertFalse(before["dependencies"][-1]["git_visible"])
        data.unlink()
        after = self.check("MISSING_DEPENDENCY", "BROKEN_REFERENCE", "STALE_EVIDENCE")
        self.assertEqual(before["repositories"], after["repositories"])
        self.assertNotEqual(before["input_sha256"], after["input_sha256"])
        data.write_text("a,c")
        self.check("DEPENDENCY_CHANGED", "STALE_EVIDENCE")
        data.write_text("a,b")
        self.check()

    def test_ten_expected_eight_returned_duplicate_and_skipped(self):
        self.prepare()
        result = self.freeze()
        result["results"] = result["results"][:8]
        self.receipt(result)
        report = self.check("MISSING_TEST", "MISSING_TEST")
        self.assertEqual([r["test"] for r in report["issues"]], ["check-8", "check-9"])
        result["exit"] = 1
        result["results"] += [dict(test="check-0", outcome="SKIP"), dict(test="other", outcome="PASS")]
        self.receipt(result)
        self.check("RUNNER_ERROR", "DUPLICATE_RESULT", "TEST_NOT_PASSED",
                   "UNEXPECTED_TEST", "MISSING_TEST", "MISSING_TEST")
        self.freeze()
        self.check()

    def test_result_replacement_and_scope_change(self):
        self.prepare()
        data = self.freeze()
        path = self.folder / "results.json"
        path.write_bytes(path.read_bytes() + b" ")
        self.check("EVIDENCE_MISMATCH")
        path.unlink()
        self.check("MISSING_EVIDENCE")
        data["end_input_sha256"] = "0" * 64
        self.receipt(data)
        self.check("UNSTABLE_INPUT")
        data["scope"] = dict(self.scope, project="reports")
        self.receipt(data)
        with self.assertRaisesRegex(ValueError, "binding"):
            impact.inspect(self.selected)

    def test_cannot_trim_expected_list_or_omit_runner_exit(self):
        self.prepare()
        data = self.freeze()
        self.plan["tests"].pop()
        self.save()
        self.check("PLAN_CHANGED", "UNEXPECTED_TEST")
        del data["exit"]
        self.receipt(data)
        with self.assertRaisesRegex(ValueError, "fields"):
            impact.inspect(self.selected)
        for tests in ([], ["a", "a"]):
            self.plan["tests"] = tests
            self.save()
            with self.assertRaisesRegex(ValueError, "expected test"):
                impact.inspect(self.selected)

    def test_document_evidence_disappears_without_git_change(self):
        self.prepare()
        self.freeze()
        (self.sample / "documents/T-01/decisions/D1.json").unlink()
        r = self.check("DOCUMENTS_INCOMPLETE", "DOCUMENT_GAP", "VERSION_MISMATCH", "STALE_EVIDENCE")
        self.assertEqual(r["issues"][1]["gap"]["id"], "D1")

    def test_prior_record_is_an_input_not_a_new_grant(self):
        self.prepare()
        portfolio_demo.add_receipt(self.base / "samples", self.registry, "templates", "T-01",
                                   "FAIL", decision=("PAUSED", "fixture"))
        self.freeze()
        result = self.check()
        self.assertEqual(result["decision"]["state"], "PAUSED")
        self.assertEqual(result["prior_verification"]["verdict"], "FAIL")
        text = impact.summary(result)
        for field in ("PAUSED", "FAIL", "grants no permission"):
            self.assertIn(field, text)
        (self.sample / "records/test.log").unlink()
        self.check("STALE_EVIDENCE")

    def test_staged_links_checked_independently_of_disk(self):
        self.prepare()
        path = self.repo / "guide.md"
        self.plan["changes"] = [dict(repo="app", path=path.name, purposes=["spec"])]
        for bad_index, bad_disk in ((True, False), (False, True), (True, True), (False, False)):
            with self.subTest(index=bad_index, disk=bad_disk):
                path.write_text("[data](missing.csv)" if bad_index else "# Staged")
                ds.git(self.repo, "add", "--", path.name)
                path.write_text("[data](missing.csv)" if bad_disk else "# Query\n")
                self.freeze()
                r = self.check(*(["UNDECLARED_REFERENCE"] * (bad_index + bad_disk)))
                self.assertTrue(r["evidence"]["matching"])
                if bad_index:
                    gap = next(i for i in r["issues"] if i.get("layer") == "staged")
                    self.assertEqual(gap["blob"], ds.git(self.repo, "rev-parse", ":guide.md").decode().strip())

    def test_staged_anchor_uses_staged_target(self):
        self.prepare({"guide.md": "[chapter](other.md#intro)", "other.md": "# Intro"})
        self.bind("guide.md")
        self.bind("other.md")
        path = self.repo / "other.md"
        path.write_text("# Missing")
        ds.git(self.repo, "add", "--", path.name)
        path.write_text("# Intro")
        self.plan["changes"] = [dict(repo="app", path=path.name, purposes=["spec"])]
        self.freeze()
        self.assertEqual(self.check("MISSING_ANCHOR")["issues"][0]["layer"], "staged")

    def test_exemption_does_not_hide_markdown_errors(self):
        self.prepare()
        path = self.repo / "release.md"
        for body, gaps in (("[data](missing.csv)", ["UNDECLARED_REFERENCE"]), ("# summary", [])):
            path.write_text(body)
            self.plan["changes"] = []
            self.save()
            identity = impact.inspect(self.selected)["changes"][0]["change_sha256"]
            exception = dict(by="editor", reason="no spec impact", at="2026-01-02T00:00:00Z",
                             change_sha256=identity)
            self.plan["changes"] = [dict(repo="app", path=path.name, exception=exception)]
            self.freeze()
            self.check(*gaps)

    def test_local_parent_and_markdown_syntax(self):
        fences = chr(96) * 2
        target = "../b.md#Column"
        link = f'[b]({target} "Title")'
        self.prepare({"docs/sub/a.md": link + "\n" + fences + "[code](absent)" + fences,
                      "docs/b.md": "# [Column](file.txt)", "docs/file.txt": "data"})
        for name in ("docs/sub/a.md", "docs/b.md", "docs/file.txt"):
            self.bind(name)
        self.freeze()
        self.check()
        for target in ("../../../out", "../../.git/config", "%2e%2e/../../out", "/outside"):
            issues = []
            impact.check_links([("spec", "app", "docs/sub/a.md", [target])], set(), {}, issues)
            self.assertEqual(issues[0]["code"], "INVALID_LINK")

    def test_reject_ambiguous_file_spellings_before_dependency_read(self):
        self.prepare()
        self.bind("guide.md")
        item = dict(self.plan["dependencies"][0], path="Guide.md")
        for rows in ([item], [self.plan["dependencies"][0], item]):
            self.plan["dependencies"] = rows
            self.save()
            with self.assertRaisesRegex(ValueError, "aliased file path"):
                impact.inspect(self.selected)
        self.plan["dependencies"] = []
        self.plan["changes"] = [dict(repo="app", path=p, purposes=["spec"])
                                for p in ("café.md", "cafe\u0301.md")]
        self.save()
        with self.assertRaisesRegex(ValueError, "aliased file path"):
            impact.inspect(self.selected)

    def test_ignored_directory_and_special_replacements_are_not_absent(self):
        self.prepare({"item.csv": "x"})
        f = self.repo / "item.csv"
        f.unlink()
        ds.git(self.repo, "add", "--", f.name)
        (self.repo / ".git/info/exclude").write_text("item.csv\n")
        self.plan["changes"] = [dict(repo="app", path=f.name, purposes=["spec"])]
        self.freeze()
        self.check()
        f.mkdir()
        self.assertEqual(self.check("IGNORED_REPLACEMENT")["issues"][0]["kind"], "directory")
        f.rmdir()
        os.mkfifo(f)
        with self.assertRaisesRegex(ValueError, "unsupported replacement"):
            impact.inspect(self.selected)
        f.unlink()
        self.check()

    def test_permissions_diagnostic_and_component_not_a_directory(self):
        self.prepare()
        f = self.repo / "guide.md"
        f.chmod(0o644)
        self.freeze()
        f.chmod(0o600)
        text = impact.summary(self.check("STALE_EVIDENCE"))
        self.assertIn("app/guide.md 0o600", text)
        f.chmod(0o644)
        self.check()
        self.plan["dependencies"] = [dict(repo="app", path="guide.md/sub", purpose="spec",
                                          kind="input", sha256="0"*64)]
        self.freeze()
        self.check("MISSING_DEPENDENCY")

    def test_invalid_zone_cannot_verify_a_run(self):
        self.prepare()
        result = self.freeze()
        self.receipt(dict(result, tested_at="2026-01-01T00:00:00+00:60"))
        with self.assertRaisesRegex(ValueError, "timestamp"):
            impact.inspect(self.selected)
        self.receipt(dict(result, tested_at="2026-01-01T00:00:00.123456789Z"))
        self.check()

    def test_staged_different_from_both_head_and_worktree(self):
        self.prepare()
        path = self.repo / "guide.md"
        path.write_text("staged only")
        ds.git(self.repo, "add", "--", path.name)
        path.write_text("# Query\n")
        self.freeze()
        row = self.check("UNREGISTERED_CHANGE")["changes"][0]
        self.assertEqual(set(row["layers"]), {"staged", "worktree"})
        self.assertEqual(row["layers"]["staged"]["before"], row["layers"]["worktree"]["after"])

    def test_committed_rename_and_executable_mode(self):
        self.prepare()
        ds.git(self.repo, "mv", "--", "guide.md", "new.md")
        ds.git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
               "commit", "-qm", "Rename synthetic file")
        (self.repo / "new.md").chmod(0o755)
        self.freeze()
        changes = self.check("UNREGISTERED_CHANGE", "UNREGISTERED_CHANGE")["changes"]
        rows = {r["path"]: r["layers"] for r in changes}
        self.assertEqual(rows["guide.md"]["committed"]["kind"], "DELETED")
        self.assertEqual(rows["new.md"]["committed"]["same_blob_deleted"], "guide.md")
        self.assertEqual(rows["new.md"]["worktree"]["kind"], "MODE")

    def test_unborn_repository_and_no_document_exception_expiry(self):
        self.prepare({})
        file = self.repo / "notes"
        file.write_text("temporary")
        self.save()
        result = impact.inspect(self.selected)
        identity = result["changes"][0]["change_sha256"]
        exception = dict(by="reviewer", reason="no document impact", at="2026-01-02T00:00:00Z",
                         change_sha256=identity)
        self.plan["changes"] = [dict(repo="app", path=file.name, exception=exception)]
        self.freeze()
        self.check()
        self.bind(file.name)
        self.freeze()
        self.check("EXPIRED_EXCEPTION")
        self.plan["dependencies"] = []
        file.write_text("different")
        self.freeze()
        self.check("EXPIRED_EXCEPTION")
        file.unlink()
        self.freeze()
        self.check("OBSOLETE_REGISTRATION")

    def test_new_skill_and_command_presence_do_not_prove_execution(self):
        self.prepare({"tool": "# offline only", "tools/SKILL.md": "# Skill"})
        self.bind("tool", "command")
        self.freeze()
        self.check("NOT_EXECUTABLE", "UNDECLARED_CAPABILITY")
        self.bind("tools/SKILL.md", "capability")
        (self.repo / "tool").chmod(0o755)
        self.plan["changes"] = [dict(repo="app", path="tool", purposes=["spec"])]
        self.freeze()
        self.check()

    def test_denied_ignored_paths_never_opened(self):
        self.prepare({".gitignore": "local/\n"})
        (self.repo / "local").mkdir()
        private = self.repo / "local/hidden"
        private.write_text("fixture")
        self.bind("local/hidden")
        self.save()
        self.cfg["projects"]["templates"]["deny"].append("app/local")
        selected = portfolio.select(self.cfg, self.base, "templates", "T-01")
        real = ds.reader
        def watch(path, *args, **kwargs):
            self.assertNotEqual(path, private)
            return real(path, *args, **kwargs)
        with patch.object(ds, "reader", side_effect=watch):
            with self.assertRaisesRegex(ValueError, "permission"):
                impact.inspect(selected)
        private.unlink()
        private.symlink_to(self.repo / ".gitignore")
        with self.assertRaisesRegex(ValueError, "linked"):
            impact.inspect(self.selected)
        self.plan["dependencies"][0]["path"] = "../outside"
        self.save()
        with self.assertRaisesRegex(ValueError, "permission"):
            impact.inspect(self.selected)

    def test_changed_during_check_and_mismatched_scope(self):
        self.prepare()
        self.freeze()
        first = impact.inspect(self.selected)
        with patch.object(impact, "inspect", side_effect=[first, {}]):
            with self.assertRaisesRegex(ValueError, "changed"):
                impact.query(self.registry, "templates", "T-01")
        self.plan["scope"] = dict(self.scope, target="unrelated")
        self.save()
        with self.assertRaisesRegex(ValueError, "binding"):
            impact.inspect(self.selected)

    def test_full_cli_four_projects_from_empty_dir_and_no_writes(self):
        portfolio_demo.create(self.base / "samples", self.registry)
        for project in ("reports", "templates"):
            documents_demo.create(self.registry, project, "T-01")
            impact_demo.create(self.registry, project)
        for name in ("project-check", "impact.py", "impact_git.py", "documents.py",
                     "portfolio.py", "devstatus.py", "materials.py"):
            shutil.copy2(ds.BASE / name, self.base)
        cwd = self.base / "empty"
        cwd.mkdir()
        def capture():
            return {str(p.relative_to(self.base)): (p.stat().st_mode, p.stat().st_mtime_ns,
                    sha(p.read_bytes()) if p.is_file() else None) for p in self.base.rglob("*")}
        before = capture()
        for project, task, code in (("templates", "T-01", 0), ("reports", "T-01", 2),
                                    ("manuals", "DOC-9", 2), ("lab", "NEW-7", 2),
                                    ("templates", "unknown", 1)):
            p = subprocess.run([self.base / "project-check", project, task], cwd=cwd,
                               capture_output=True, text=True, timeout=20)
            self.assertEqual(p.returncode, code, p.stderr)
            result = json.loads(p.stdout)
            self.assertEqual(result["verdict"], ["PASS", "ERROR", "BLOCKED"][code])
            if project == "reports":
                self.assertEqual([i["test"] for i in result["issues"]], ["original", "one-decision"])
                self.assertEqual(result["changes"][0]["path"], "export.py")
            if project in ("lab", "manuals"):
                self.assertEqual(result["issues"], [{"code": "MISSING_PLAN"}])
        self.assertEqual(before, capture())


    def test_matching_failure_from_the_same_suite_blocks_pass(self):
        self.prepare()
        portfolio_demo.add_receipt(self.base / "samples", self.registry, "templates", "T-01", "FAIL")
        self.plan["suite"] = "synthetic"
        self.freeze()
        self.check("CONFLICTING_PRIOR_FAILURE")

    def test_code_example_cannot_supply_a_real_anchor(self):
        self.prepare({"guide.md": "[see][id]\n[id]: ./api.md#intro\n",
                      "api.md": "```md\n# intro\n[bad](missing.md)\n```\n"})
        self.bind("guide.md", "markdown")
        self.bind("api.md", "markdown")
        self.freeze()
        self.check("MISSING_ANCHOR")

    def test_hooks_disabled_broken_or_absent_leave_findings_unchanged(self):
        self.prepare()
        self.freeze()
        (self.repo / "unreported").write_text("new")
        expected = self.check("UNREGISTERED_CHANGE", "STALE_EVIDENCE")
        hook = self.repo / ".git/hooks/post-index-change"
        hook.parent.mkdir(exist_ok=True)
        for permissions in (0o644, 0o755):
            hook.write_text("#!/bin/sh\nexit 9\n")
            hook.chmod(permissions)
            self.assertEqual(self.check("UNREGISTERED_CHANGE", "STALE_EVIDENCE"), expected)


    def test_registered_changed_markdown_is_an_entrypoint(self):
        self.prepare()
        path = self.repo / "guide.md"
        path.write_text("[fields](missing.csv)")
        self.plan["changes"] = [dict(repo="app", path=path.name, purposes=["spec"])]
        self.freeze()
        gap = self.check("UNDECLARED_REFERENCE")["issues"][0]
        self.assertEqual((gap["purpose"], gap["source"], gap["path"]),
                         ("spec", "guide.md", "missing.csv"))
        path.write_text("[fields](fields.csv)")
        (self.repo / "fields.csv").write_text("header")
        self.bind("fields.csv")
        self.plan["changes"].append(dict(repo="app", path="fields.csv", purposes=["spec"]))
        self.freeze()
        self.check()

    def test_missing_or_ambiguous_reference_definition(self):
        self.prepare({"guide.md": "[read][GUIDE label]\n[read][other]\n"
                                  "[guide   label]: guide.md\n[Guide label]: guide.md\n"})
        self.bind("guide.md", "markdown")
        self.freeze()
        self.check("DUPLICATE_DEFINITION", "MISSING_DEFINITION")

    def test_inline_code_titles_duplicate_headings_and_collapsed_reference(self):
        self.prepare({"guide.md": "[install][]\n[INSTALL]: api.md#run-cli-1\n",
                      "api.md": "# Run `cli`\n# Run `cli`\n"})
        self.bind("guide.md", "markdown")
        self.bind("api.md", "markdown")
        self.freeze()
        self.check()

    def test_reserved_original_is_not_a_file_on_disk(self):
        self.prepare({"guide.md": "[nothing](@original)"})
        self.bind("guide.md", "markdown")
        self.freeze()
        self.check("UNDECLARED_REFERENCE")

    def test_reference_in_code_does_not_create_a_dependency(self):
        self.prepare({"guide.md": "`[read][bad]`\n```\n[x][bad]\n```\n"})
        self.bind("guide.md", "markdown")
        self.freeze()
        self.check()


    def test_index_delete_then_ignored_replacement_is_not_absent(self):
        self.prepare({"export.csv": "a,b"})
        path = self.repo / "export.csv"
        path.unlink()
        ds.git(self.repo, "add", "--", path.name)
        (self.repo / ".git/info/exclude").write_text("*.csv\n")
        path.write_text("unexpected")
        self.plan["changes"] = [dict(repo="app", path=path.name, purposes=["spec"])]
        actual = ds.reader
        def no_hidden(candidate, *args, **kwargs):
            self.assertNotEqual(candidate, path)
            return actual(candidate, *args, **kwargs)
        with patch.object(ds, "reader", side_effect=no_hidden):
            self.freeze()
            report = self.check("IGNORED_REPLACEMENT")
            self.assertEqual(report["changes"][0]["working"], ["ignored"])
        self.bind(path.name)
        self.freeze()
        self.check()
        proof = recovery.rehearse(self.registry, "templates", "T-01")
        self.assertEqual((proof["reproduction"], proof["strict"]), ("MATCH", "PASS"))

    def test_disconnected_baseline_with_identical_files_is_refused(self):
        self.prepare()
        tree = ds.git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip()
        other = ds.git(self.repo, "-c", "user.name=Sample", "-c", "user.email=demo@example.invalid",
                       "commit-tree", tree, "-m", "Unrelated root").decode().strip()
        self.plan["baseline"]["app"] = other
        self.save()
        with self.assertRaisesRegex(ValueError, "ancestor"):
            impact.inspect(self.selected)

    def test_duplicate_conflict_must_not_display_as_full_pass(self):
        self.prepare()
        result = self.freeze()
        result["results"].append(dict(test="check-1", outcome="FAIL"))
        self.receipt(result)
        r = self.check("TEST_NOT_PASSED", "DUPLICATE_RESULT")
        self.assertIn("9/10", impact.summary(r))

    def test_multiline_filename_keeps_one_line_per_event(self):
        self.prepare()
        (self.repo / "note\nPASS").write_text("changed")
        self.freeze()
        report = self.check("UNREGISTERED_CHANGE")
        self.assertEqual(report["changes"][0]["path"], "note\nPASS")
        self.assertNotIn("\nPASS", impact.summary(report))

    def test_unfamiliar_multi_level_project_and_change_ids(self):
        for project, task, folder in [("typekit", "LIB-84", "packages/core"),
                                      ("siteΩ", "content-3", "site docs")]:
            source = self.base / "samples" / project
            cfg = dict(root="samples/" + project, deny=["private"],
                       repositories={"main": {"root": folder}},
                       changes={task: dict(requires=["main"], records="record.json", target="local")})
            self.cfg["projects"][project] = cfg
            self.registry.write_text(json.dumps(self.cfg))
            repo = source / folder
            portfolio_demo.init_repo(repo, {"index.md": "# Entry\n"})
            (repo / "index.md").write_text("[guide](missing.md)")
            selected = portfolio.select(self.cfg, self.base, project, task)
            scope = dict(selected.binding, target=selected.target)
            check = source / "checks" / task
            check.mkdir(parents=True)
            plan = dict(schema="check-plan/1", scope=scope, baseline={"main":
                        ds.git(repo, "rev-parse", "HEAD").decode().strip()},
                        documents={"reference": dict(repo="main", version="first")},
                        changes=[dict(repo="main", path="index.md", purposes=["reference"])],
                        dependencies=[], suite="reader", tests=["lookup"])
            impact_demo.write(check, "plan.json", plan)
            row = impact.query(self.registry, project, task)
            self.assertEqual(row["scope"], scope)
            self.assertEqual(row["changes"][0]["layers"]["worktree"]["kind"], "MODIFIED")
            self.assertCountEqual([i["code"] for i in row["issues"]],
                                  ["DOCUMENTS_INCOMPLETE", "VERSION_MISMATCH",
                                   "UNDECLARED_REFERENCE", "MISSING_EVIDENCE"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
