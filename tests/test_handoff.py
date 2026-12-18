"""Failure cases and end-to-end reconstruction using only isolated local fixtures."""
import ast
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import devstatus as ds
import documents_demo
import handoff
import impact
import impact_demo
import materials
import portfolio
import portfolio_demo
import recovery


def put(path, value):
    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(raw)
    return hashlib.sha256(raw).hexdigest()


def snapshot(base):
    return {str(p.relative_to(base)): (p.stat().st_mode, p.stat().st_mtime_ns,
            recovery.sha(p.read_bytes()) if p.is_file() else None) for p in base.rglob("*")}


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix=".test-", dir=ds.BASE)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.registry = self.base / "portfolio.json"
        self.config = json.loads((ds.BASE / "portfolio.json").read_text())
        for key, row in self.config["projects"].items():
            row["root"] = "fixtures/" + key
        self.registry.write_text(json.dumps(self.config))
        self.root = self.base / "fixtures/reports"

    def reports(self):
        portfolio_demo.init_repo(self.root / "spec", {"guide.md": "Report spec\n"})
        portfolio_demo.init_repo(self.root / "app", {"export.py": "VERSION = 1\n"})
        portfolio_demo.add_receipt(self.base / "fixtures", self.registry, "reports", "T-01",
                                   "PASS", decision=("PAUSED", "pause-id"))
        (self.root / "app/export.py").write_text("VERSION = 2\n")
        documents_demo.create(self.registry, "reports", "T-01")

    def small(self, project="woodcut", task="P-72", *, pack=False):
        """Unrelated names, ignored dependency, executable entry, separate historical observation."""
        root = self.base / ("secondary/" + project)
        repo = root / "pkg/work Δ"
        scope = dict(project=project, change=task, target=project + "-local")
        self.config["projects"][project] = dict(root=str(root.relative_to(self.base)),
            repositories={"core": {"root": "pkg/work Δ"}}, deny=["restricted"],
            changes={task: dict(requires=["core"], records="logs/observation.json", target=scope["target"])})
        self.registry.write_text(json.dumps(self.config))
        portfolio_demo.init_repo(repo, {"overview.md": "# Entry\n[data](fields.tsv)\n",
                                       ".gitignore": "fields.tsv\n", "bin/entry": "offline entry"})
        (repo / "bin/entry").chmod(0o755)
        put(repo / "fields.tsv", b"header")
        put(root / "restricted/never", b"not authorized")
        sel = portfolio.select(self.config, self.base, project, task)
        doc = root / "documents" / task
        revision = dict(document="handbook", purpose="reference", version="edition6", stage="CANDIDATE",
                        parent=None, materials=[], source=dict(path="original.md",
                        sha256=put(doc / "original.md", b"[open](overview.md#entry)")))
        if pack:
            data = dict(collection="shared", version="v3", upstream="synthetic", license="demo",
                        items=[dict(id="label", title="Name", text="offline format")])
            digest = put(materials.ROOT / "shared/versions/v3.json", data)
            revision["materials"].append(dict(collection="shared", version="v3", item="label", sha256=digest))
        event = dict(scope=scope, id="e5", purpose="reference", kind="ADOPT", version="edition6",
                     revision_sha256=ds.digest(revision), supersedes=None, by="editor",
                     quote="use edition 6", reason="new heading", at="2026-01-01T00:00:00Z")
        ref = dict(id="e5", purpose="reference", source=dict(path="adopt.json",
                   sha256=put(doc / "adopt.json", event)))
        put(doc / "catalog.json", dict(schema="catalog/1", scope=scope, revisions=[revision],
                                     decisions=[ref], trials=[]))
        workspace = sel.read()["workspace"]
        obs = dict(scope="workspace", input_sha256=workspace["input_sha256"], target=scope["target"],
                   build_sha256="e" * 64, observed_at="2026-01-02T01:02:03Z", evidence="run.log",
                   evidence_sha256=put(root / "logs/run.log", b"historical fixture"))
        put(sel.record, dict(project=project, change=task, runtime=obs))
        folder = root / "checks" / task
        deps = [dict(repo="core", path=path, purpose="reference", kind=kind,
                     sha256=recovery.sha((repo / path).read_bytes())) for path, kind in
                (("overview.md", "markdown"), ("fields.tsv", "input"), ("bin/entry", "command"))]
        plan = dict(schema="check-plan/1", scope=scope, baseline={"core": workspace["repositories"][0]["head_sha"]},
                    documents={"reference": dict(repo="core", version="edition6")}, dependencies=deps,
                    changes=[dict(repo="core", path="bin/entry", purposes=["reference"])],
                    suite="fixture-v2", tests=["local-read"])
        sha = put(folder / "plan.json", plan)
        first = impact.inspect(sel)
        self.assertEqual([i["code"] for i in first["issues"]], ["MISSING_EVIDENCE"])
        data = dict(scope=scope, suite=plan["suite"], plan_sha256=sha, input_sha256=first["input_sha256"],
                    end_input_sha256=first["input_sha256"], tested_at="2026-01-03T00:00:00Z",
                    exit=0, results=[dict(test="local-read", outcome="PASS")])
        put(folder / "receipt.json", dict(scope=scope, evidence_sha256=put(folder / "results.json", data)))
        return root

    def test_four_layers_pause_and_missing_tests_survive_reconstruction(self):
        self.reports()
        impact_demo.create(self.registry, "reports")
        before = snapshot(self.base)
        r = handoff.query(self.registry, "reports", "T-01")
        self.assertEqual(r["adoption"]["spec"]["version"], "v2")
        self.assertEqual([e["kind"] for e in r["discussions"] if e["version"] == "v4"],
                         ["DISCUSS", "DRAFT"])
        self.assertEqual(len(r["trials"]), 3)
        self.assertTrue(all(t["approval"] == t["deployment"] == "UNKNOWN" and
                            t["retained_at"] for t in r["trials"]))
        self.assertIn("Stay paused", r["next_step"])
        text = handoff.summary(r)
        for detail in ("[acceptance]", "Supersedes D1", "app/export.py", "8/10", "Evidence status MATCH",
                       r["state_sha256"], "NOT_RUN"):
            self.assertIn(detail, text)
        self.assertEqual(r["verification"]["applicability"], "STALE")
        self.assertEqual([g["test"] for g in r["issues"] if "test" in g], ["original", "one-decision"])
        proof = recovery.rehearse(self.registry, "reports", "T-01")
        self.assertEqual((proof["reproduction"], proof["strict"], proof["decision"]),
                         ("MATCH", "BLOCKED", "PAUSED"))
        self.assertEqual(proof["restored_sha256"], r["state_sha256"])
        self.assertEqual(snapshot(self.base), before)

    def test_no_history_and_no_plan_are_not_filled_in(self):
        repo = self.base / "fixtures/lab/drafts"
        portfolio_demo.init_repo(repo, {})
        put(repo / "draft", b"not yet committed")
        row = handoff.query(self.registry, "lab", "NEW-7")
        self.assertIsNone(row["workspace"]["repositories"][0]["head_sha"])
        self.assertEqual(row["verification"]["verdict"], "MISSING")
        self.assertEqual(row["adoption"], {})
        self.assertEqual(row["clients"]["real_clients"], "NOT_RUN")
        self.assertEqual(recovery.rehearse(self.registry, "lab", "NEW-7")["strict"], "BLOCKED")

    def test_state_is_rebuilt_and_no_other_project_or_private_file_is_read(self):
        self.reports()
        other = self.small()
        before = handoff.query(self.registry, "reports", "T-01")
        put(self.root / "handoff.json", {"control": "RESUMED", "release": "approved"})
        real = ds.reader
        def watched(path, *args, **kwargs):
            self.assertFalse(path.is_relative_to(other) or path.is_relative_to(self.root / "private"))
            self.assertNotEqual(path, self.root / "handoff.json")
            return real(path, *args, **kwargs)
        with patch.object(ds, "reader", side_effect=watched):
            bundle = recovery.capture(self.registry, "reports", "T-01")
        self.assertEqual(bundle["original"], before)
        self.assertEqual(before["release"], "UNKNOWN")
        self.assertNotIn(str(ds.BASE), json.dumps(before))
        self.assertNotIn("woodcut", json.dumps(before))

    def test_nonretained_entry_is_neither_opened_nor_restored(self):
        self.reports()
        folder = self.root / "documents/T-01"
        path = folder / "catalog.json"
        data = json.loads(path.read_text())
        trial = data["trials"][0]
        trial["retention"] = None
        path.write_text(json.dumps(data))
        file = folder / trial["entry"]["path"]
        file.unlink()
        file.symlink_to(self.root / "private/marker.txt")
        proof = recovery.rehearse(self.registry, "reports", "T-01")
        self.assertFalse(any("trials/p1/" in f["path"] for f in proof["files"]))
        self.assertIn("TRIAL_UNAVAILABLE", [i["code"] for i in proof["issues"]])

    def test_two_unfamiliar_projects_can_be_restored_separately(self):
        for name, change in (("woodcut", "P-72"), ("toolΩ", "spec-12")):
            self.small(name, change)
            r = handoff.query(self.registry, name, change)
            self.assertEqual(r["adoption"]["reference"]["version"], "edition6")
            self.assertEqual(r["runtime"]["last_observation"]["build_sha256"], "e"*64)
            self.assertEqual(r["runtime"]["live"], "UNKNOWN")
            self.assertEqual(r["control"]["state"], "UNKNOWN")
            proof = recovery.rehearse(self.registry, name, change)
            self.assertEqual(proof["strict"], "PASS")
            self.assertEqual(proof["reproduction"], "MATCH")
            modes = {item["path"]: item["mode"] for item in proof["files"]}
            self.assertEqual(modes["sample/pkg/work Δ/bin/entry"], "0o755")
            self.assertIn("sample/pkg/work Δ/fields.tsv", modes)
            self.assertNotIn("sample/restricted/never", modes)

    def test_rehearsal_uses_the_pinned_public_pack_under_its_own_root(self):
        with patch.object(materials, "ROOT", self.base / "public"):
            self.small(pack=True)
            bundle = recovery.capture(self.registry, "woodcut", "P-72")
            self.assertIn("public/shared/versions/v3.json", bundle["files"])
            (materials.ROOT / "shared/versions/v3.json").unlink()
            with tempfile.TemporaryDirectory(prefix=".test-", dir=ds.BASE) as tmp:
                registry = recovery.restore(bundle, Path(tmp))
                self.assertEqual(recovery.replay(registry, bundle["original"]["scope"]), bundle["original"])

    def test_missing_ignored_dependency_and_executable_are_detected(self):
        root = self.small()
        repo = root / "pkg/work Δ"
        (repo / "fields.tsv").unlink()
        (repo / "bin/entry").chmod(0o644)
        row = handoff.query(self.registry, "woodcut", "P-72")
        self.assertTrue({"MISSING_DEPENDENCY", "NOT_EXECUTABLE", "STALE_EVIDENCE"}
                        <= {gap["code"] for gap in row["issues"]})
        with self.assertRaisesRegex(ValueError, "missing declared dependency"):
            recovery.capture(self.registry, "woodcut", "P-72")

    def test_recheck_source_mode_after_replay(self):
        self.reports()
        path = self.root / "documents/T-01/v2/guide.md"
        path.chmod(0o644)
        replay = recovery.replay
        def drift(*args):
            result = replay(*args)
            path.chmod(0o744)
            return result
        with patch.object(recovery, "replay", side_effect=drift):
            with self.assertRaisesRegex(ValueError, "source content or mode changed"):
                recovery.rehearse(self.registry, "reports", "T-01")
        path.chmod(0o644)
        self.assertEqual(recovery.rehearse(self.registry, "reports", "T-01")["reproduction"], "MATCH")

    def test_only_the_approved_binary_is_recoverable(self):
        self.reports()
        folder = self.root / "documents/T-01"
        path = folder / "catalog.json"
        catalog = json.loads(path.read_text())
        trial = catalog["trials"][0]
        binary = b"\x89PNG\r\n\x1a\n\x00\xff"
        trial["entry"] = dict(path="p1.png", sha256=put(folder / "p1.png", binary))
        grant = folder / trial["retention"]["path"]
        data = json.loads(grant.read_text())
        data["trial_sha256"] = ds.digest({k: v for k, v in trial.items() if k != "retention"})
        grant.write_text(json.dumps(data))
        trial["retention"]["sha256"] = recovery.sha(grant.read_bytes())
        path.write_text(json.dumps(catalog))
        bundle = recovery.capture(self.registry, "reports", "T-01")
        self.assertEqual(bundle["original"]["trials"][0]["state"], "RECOVERABLE")
        self.assertEqual(bundle["files"]["sample/documents/T-01/p1.png"][1], binary)
        self.assertEqual(recovery.rehearse(self.registry, "reports", "T-01")["reproduction"], "MATCH")

    def test_missing_either_strict_evidence_file_prevents_match(self):
        root = self.small()
        for name in ("receipt.json", "results.json"):
            path = root / "checks/P-72" / name
            raw = path.read_bytes()
            path.unlink()
            with self.assertRaisesRegex(ValueError, "missing check evidence: " + name):
                recovery.capture(self.registry, "woodcut", "P-72")
            path.write_bytes(raw)
        self.assertEqual(recovery.rehearse(self.registry, "woodcut", "P-72")["strict"], "PASS")

    def test_source_local_excludes_are_rebuilt_only_for_captured_inputs(self):
        root = self.small()
        repo = root / "pkg/work Δ"
        # Moving the rule changes a tracked file. Recovery must preserve that blocker too.
        (repo / ".gitignore").write_text("# tracked\n")
        (repo / ".git/info/exclude").write_text("/fields.tsv\n/unrelated-private\n")
        ds.git(repo, "branch", "-m", "renamed")
        bundle = recovery.capture(self.registry, "woodcut", "P-72")
        self.assertEqual(bundle["repos"]["core"]["excluded"], ["fields.tsv"])
        with tempfile.TemporaryDirectory(prefix=".test-", dir=ds.BASE) as tmp:
            registry = recovery.restore(bundle, Path(tmp))
            new = Path(tmp) / "sample/pkg/work Δ"
            self.assertEqual((new / ".git/info/exclude").read_text(), "/fields.tsv\n")
            self.assertEqual(ds.git(new, "symbolic-ref", "HEAD"), b"refs/heads/renamed\n")
            self.assertEqual(recovery.replay(registry, bundle["original"]["scope"]), bundle["original"])
        proof = recovery.rehearse(self.registry, "woodcut", "P-72")
        self.assertEqual((proof["reproduction"], proof["strict"]), ("MATCH", "BLOCKED"))

    def test_single_repo_colocated_records_outside_git_inputs(self):
        root = self.base / "single"
        portfolio_demo.init_repo(root, {"readme.txt": "a"})
        self.config["projects"]["solo"] = dict(root="single", deny=["private"],
            repositories={"one": {"root": "."}},
            changes={"F-5": dict(requires=["one"], records="records/control.json", target="local")})
        self.registry.write_text(json.dumps(self.config))
        path = root / "records/control.json"
        put(path, dict(project="solo", change="F-5",
                       decision=dict(state="PAUSED", id="stop", decided_at="2026-01-01T00:00:00Z")))
        with self.assertRaisesRegex(ValueError, "overlaps task records"):
            portfolio.query(self.registry, "solo", "F-5")
        (root / ".git/info/exclude").write_text("records/\n")
        proof = recovery.rehearse(self.registry, "solo", "F-5")
        self.assertEqual((proof["reproduction"], proof["decision"]), ("MATCH", "PAUSED"))
        self.assertEqual(proof["strict"], "BLOCKED")

    def test_required_decisions_need_their_catalog(self):
        self.reports()
        path = self.root / "documents/T-01/catalog.json"
        original = path.read_bytes()
        path.unlink()
        self.assertEqual(handoff.query(self.registry, "reports", "T-01")["documents"]["status"],
                         "MISSING")
        with self.assertRaisesRegex(ValueError, "missing catalog for registered decisions"):
            recovery.capture(self.registry, "reports", "T-01")
        path.write_bytes(original)
        self.assertEqual(recovery.rehearse(self.registry, "reports", "T-01")["reproduction"], "MATCH")

    def test_catalog_gap_propagates_without_choosing_predecessor(self):
        self.reports()
        impact_demo.create(self.registry, "reports")
        path = self.root / "documents/T-01/catalog.json"
        catalog = json.loads(path.read_text())
        catalog["decisions"].pop(1)
        path.write_text(json.dumps(catalog))
        r = handoff.query(self.registry, "reports", "T-01")
        self.assertIsNone(r["adoption"]["spec"]["version"])
        self.assertIn("VERSION_MISMATCH", {i["code"] for i in r["issues"]})
        self.assertEqual(r["control"]["state"], "PAUSED")
        self.assertEqual(r["checks"]["report"]["verdict"], "BLOCKED")
        with self.assertRaisesRegex(ValueError, "missing registered decision: D2"):
            recovery.capture(self.registry, "reports", "T-01")

    def test_mode_and_entry_mismatch_block_rehearsal(self):
        self.small()
        bundle = recovery.capture(self.registry, "woodcut", "P-72")
        with tempfile.TemporaryDirectory(prefix=".test-", dir=ds.BASE) as tmp:
            folder = Path(tmp)
            registry = recovery.restore(bundle, folder)
            entry = folder / "sample/pkg/work Δ/bin/entry"
            entry.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "mode differs"):
                recovery.verify_files(bundle, folder)
            entry.unlink()
            rebuilt = recovery.replay(registry, bundle["original"]["scope"])
            self.assertNotEqual(rebuilt["state_sha256"], bundle["original"]["state_sha256"])
            self.assertEqual(rebuilt["checks"]["report"]["verdict"], "BLOCKED")

    def test_changed_display_from_restored_process_is_rejected(self):
        self.reports()
        with patch.object(recovery, "replay", return_value={"release": "approved"}):
            with self.assertRaisesRegex(ValueError, "handoff differs"):
                recovery.rehearse(self.registry, "reports", "T-01")

    def test_restore_refuses_nonempty_and_linked_destinations(self):
        scratch = self.base / "already"
        scratch.write_text("unchanged")
        with self.assertRaisesRegex(ValueError, "empty rehearsal"):
            recovery.restore({}, self.base)
        self.assertEqual(scratch.read_text(), "unchanged")
        link = self.base / "link"
        link.symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "linked"):
            recovery.restore({}, link)

    def test_staged_version_and_working_version_both_survive(self):
        self.reports()
        repo = self.root / "app"
        ds.git(repo, "add", "--", "export.py")
        ds.git(repo, "-c", "user.name=Sample", "-c", "user.email=demo@example.invalid",
               "commit", "-qm", "New revision")
        (repo / "export.py").write_text("VERSION = 3")
        ds.git(repo, "add", "--", "export.py")
        (repo / "export.py").write_text("VERSION = 4")
        (repo / "another\nfile").write_text("notes")
        self.assertEqual(recovery.rehearse(self.registry, "reports", "T-01")["reproduction"], "MATCH")

    def test_missing_decision_never_recovers_old_authority(self):
        self.reports()
        (self.root / "documents/T-01/decisions/D2.json").unlink()
        r = handoff.query(self.registry, "reports", "T-01")
        self.assertIsNone(r["adoption"]["spec"]["version"])
        self.assertIn("NO_CONFIRMED_VERSION", {gap["code"] for gap in r["issues"]})
        with self.assertRaises(FileNotFoundError):
            recovery.capture(self.registry, "reports", "T-01")

    def test_sequential_scan_larger_than_cache_does_not_evict_every_hit(self):
        cache = ds.ByteCache(8)
        with patch.object(ds, "content_hashes", wraps=ds.content_hashes) as hashes:
            for expected in (4, 6, 8):
                scan_id = object()
                for i in range(4):
                    raw = bytes([i]) * 4
                    result = cache.hashes(str(i), raw, "sha1", scan_id)
                    self.assertEqual(result[0], hashlib.sha256(raw).hexdigest())
                    self.assertLessEqual(cache.size, cache.budget)
                self.assertEqual(hashes.call_count, expected)
            changed = cache.hashes("0", b"xxxx", "sha1", object())
            self.assertEqual(changed[0], hashlib.sha256(b"xxxx").hexdigest())
            self.assertEqual(hashes.call_count, 9)

    def test_shared_scan_exact_bytes_and_independent_recheck(self):
        import os
        root = self.small()
        repo = root / "pkg/work Δ"
        path = repo / "bin/entry"
        def query():
            return handoff.query(self.registry, "woodcut", "P-72")
        before = snapshot(self.base)
        with patch.object(ds, "content_hashes", wraps=ds.content_hashes) as hashes, \
             patch.object(ds, "fingerprint", wraps=ds.fingerprint) as reads:
            first = query()
            self.assertEqual(first["checks"]["report"]["verdict"], "PASS")
            self.assertEqual((reads.call_count, hashes.call_count), (6, 3))
            self.assertEqual(first, query())
            self.assertEqual((reads.call_count, hashes.call_count), (12, 3))
            self.assertEqual(before, snapshot(self.base))
            old = path.stat()
            path.write_bytes(b"offline other")
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.assertEqual(old.st_size, path.stat().st_size)
            self.assertNotEqual(query()["checks"]["report"]["verdict"], "PASS")
            self.assertEqual(hashes.call_count, 4)
        path.write_bytes(b"offline entry")
        self.assertEqual(query(), first)
        # Compare with both collectors scanning independently, without either cache.
        from contextlib import nullcontext
        from unittest.mock import Mock
        with patch.object(ds, "collection", return_value=nullcontext(Mock())):
            self.assertEqual(query(), first)
        (repo / "fields.tsv").write_bytes(b"hidden")
        self.assertNotEqual(query()["checks"]["report"]["verdict"], "PASS")
        (repo / "fields.tsv").write_bytes(b"header")
        collect = handoff.collect
        def change(selection):
            report = collect(selection)
            path.write_bytes(b"offline other")
            return report
        with patch.object(handoff, "collect", change), self.assertRaisesRegex(ValueError, "changed"):
            query()

    def test_concurrent_caches_and_index_only_change(self):
        from concurrent.futures import ThreadPoolExecutor
        self.reports()
        def query(_):
            return handoff.query(self.registry, "reports", "T-01")
        base = query(None)
        with ThreadPoolExecutor(3) as pool:
            self.assertEqual(list(pool.map(query, range(3))), [base] * 3)
        repo = self.root / "app"
        path = repo / "export.py"
        raw = path.read_bytes()
        path.write_text("staged")
        ds.git(repo, "add", "--", path.name)
        path.write_bytes(raw)
        changed = query(None)
        self.assertNotEqual(base["state_sha256"], changed["state_sha256"])
        self.assertEqual(changed["control"]["state"], "PAUSED")

    def test_inconsistent_reads_and_registry_rebinding_fail_closed(self):
        self.reports()
        with patch.object(handoff, "collect", side_effect=[{}, {"release": "approved"}]):
            with self.assertRaisesRegex(ValueError, "inputs changed"):
                handoff.query(self.registry, "reports", "T-01")
        self.config["projects"]["reports"]["changes"]["T-01"]["target"] = "wrong"
        self.registry.write_text(json.dumps(self.config))
        with self.assertRaisesRegex(ValueError, "scope"):
            handoff.query(self.registry, "reports", "T-01")

    def test_entrypoints_and_core_have_no_sample_dispatch(self):
        forbidden = {"reports", "manuals", "lab", "templates", "T-01", "DOC-9", "NEW-7",
                     "woodcut", "P-72", "toolΩ", "spec-12"}
        def check(source):
            def literal(n):
                if isinstance(n, ast.Constant) and isinstance(n.value, str):
                    return n.value
                if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                    a, b = literal(n.left), literal(n.right)
                    if a is not None and b is not None:
                        return a + b
            return forbidden.intersection(literal(n) for n in ast.walk(ast.parse(source)))
        self.assertEqual(check("if project == 'templates': pass"), {"templates"})
        self.assertEqual(check("if project == 'tem' + 'plates': pass"), {"templates"})
        for name in ("project-handoff", "handoff.py", "project-rehearse", "recovery.py",
                     "project-docs", "documents.py", "project-status", "devstatus.py", "portfolio.py",
                     "project-check", "impact.py", "impact_git.py"):
            self.assertFalse(check((ds.BASE / name).read_text()), name)


class StartupChecks(unittest.TestCase):
    def session(self):
        def fresh(prefix):
            tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=ds.BASE)
            self.addCleanup(tmp.cleanup)
            return Path(tmp.name)
        return recovery.Startup(fresh(".test-seed-"), fresh(".test-boot-"))

    def test_cli_receipt_uses_real_entry_and_current_authority(self):
        runtime, _ = recovery.startup_sources()
        cmd = [ds.BASE / "project-rehearse", "--startup"]
        with tempfile.TemporaryDirectory(prefix=".test-terminal-", dir=ds.BASE) as tmp:
            def call(pin, code):
                proc = subprocess.run(cmd + [pin], cwd=tmp, capture_output=True, env=ds.read_env(), timeout=60)
                self.assertEqual(proc.returncode, code, proc.stdout[:500])
                self.assertFalse(any(Path(tmp).iterdir()))
                return json.loads(proc.stdout)
            self.assertIn("unexpected startup runtime", call("0"*64, 2)["error"])
            proof = call(ds.digest(runtime), 0)
        self.assertEqual(proof["runtime"], runtime)
        self.assertEqual(proof["status"], "MATCH")
        self.assertEqual(proof["execution"], "NOT_GRANTED")
        self.assertEqual(proof["release"], "UNKNOWN")
        self.assertNotEqual(proof["original_head"], proof["current_head"])
        runs = proof["runs"]
        self.assertEqual(runs["restore"]["index"], "MISSING")
        self.assertEqual(runs["restore"]["terminal"]["command"], "ask")
        self.assertEqual(runs["upgrade"]["terminal"]["command"], "ask-loop")
        self.assertEqual(runs["rollback"]["package"], runs["restore"]["package"])
        self.assertNotEqual(runs["rollback"]["package"], runs["upgrade"]["package"])
        self.assertEqual(runs["failed_upgrade_recovery"], runs["restore"])
        self.assertEqual(len(proof["rejected"]), 6)
        self.assertEqual(len({r["work_version"] for r in runs.values()}), 1)
        for key, row in runs.items():
            revoked = key in ("current_after_revocation", "rollback")
            self.assertEqual(row["work_head"], proof["current_head" if revoked else "original_head"])
            self.assertEqual(row["access_revoked"], revoked)
            self.assertEqual(len(row["originals"]), 5 if revoked else 4)
            self.assertEqual(row["pending"], ["s"])
            self.assertEqual(row["limits"], {"spec:publish": "l"})
            self.assertEqual(row["strict"], "BLOCKED")
            self.assertTrue(row["terminal"]["isolated"])
            self.assertEqual(row["terminal"]["modules"],
                             {k:v["sha256"] for k,v in runtime["files"].items()})
        self.assertNotIn("temporary-choice-72", str(proof))

    def test_missing_or_wrong_registered_runtime_is_not_self_approved(self):
        load = ds.load
        for change in ("absent", "wrong", "permission"):
            def damaged(path, **kwargs):
                row, pin = load(path, **kwargs)
                if path.name == "devstatus-files.json":
                    if change == "absent":
                        del row["materials.py"]
                    elif change == "wrong":
                        row["project-work"][1] = "0"*64
                    else:
                        row["journal.py"][0] ^= 0o100
                return row, pin
            with patch.object(ds, "load", damaged), self.assertRaisesRegex(ValueError, "unapproved runtime"):
                recovery.startup_sources()

    def test_bad_package_is_isolated_and_does_not_replace_previous_profile(self):
        session = self.session()
        initial = session.activate(session.stage("single/1"))
        with patch.object(recovery, "cold_terminal", side_effect=AssertionError("started bad release")):
            for path in (("files", "devstatus.py", "sha256"), ("profile", "command"),
                         ("registry", "sha256"), ("tools", "python")):
                proposal = session.stage("current/2")
                target = proposal
                for field in path[:-1]:
                    target = target[field]
                target[path[-1]] = "wrong"
                with self.assertRaises(ValueError):
                    session.activate(proposal)
                self.assertEqual(session.active, "single/1")
        self.assertEqual(initial, session.activate(session.stage("single/1")))

    def test_missing_original_checkpoint_resource_mode_and_recovery(self):
        session = self.session()
        image = session.stage("single/1")
        before = snapshot(session.live)
        with patch.object(recovery, "cold_terminal", side_effect=AssertionError("executed")):
            for path in (session.log.folder / "000000000002.json", session.log.folder / "checkpoint.json",
                         session.live / recovery.START_RESOURCE, session.log.registry):
                name = path.name
                held = path.with_name(".pending-hold")
                path.rename(held)
                try:
                    with self.assertRaises((ValueError, OSError), msg=name):
                        session.activate(image)
                finally:
                    held.rename(path)
            for path in (session.log.folder / "000000000001.json", session.live / recovery.START_RESOURCE):
                mode = path.stat().st_mode & 0o777
                path.chmod(0o644)
                try:
                    with self.assertRaises(ValueError):
                        session.activate(image)
                finally:
                    path.chmod(mode)
        self.assertEqual(session.activate(image)["profile"], "single/1")
        after = snapshot(session.live)
        self.assertEqual({p:v[2] for p,v in before.items()}, {p:v[2] for p,v in after.items()})

    def test_failed_terminal_upgrade_and_reactivate_previous_protocol(self):
        session = self.session()
        old = session.activate(session.stage("single/1"))
        start = recovery.cold_terminal
        def altered(root, staged):
            reply = start(root, staged)
            response = reply["output"]
            response["replace"]["pending"] = []
            response["digest"] = ds.digest([recovery.START_REQUEST, response["replace"]])
            reply["cli_sha256"] = recovery.sha(json.dumps(response, ensure_ascii=False,
                                                           separators=(",", ":")).encode())
            return reply
        with patch.object(recovery, "cold_terminal", altered), self.assertRaisesRegex(ValueError, "controls"):
            session.activate(session.stage("current/2"))
        self.assertEqual(session.active, "single/1")
        self.assertEqual(old, session.activate(session.stage("single/1")))

    def test_revoke_after_cli_before_acceptance_and_stale_data_rollback(self):
        session = self.session()
        stage = session.stage("single/1")
        start = recovery.cold_terminal
        def withdraw(root, staged):
            reply = start(root, staged)
            session.revoke()
            return reply
        with patch.object(recovery, "cold_terminal", withdraw), self.assertRaisesRegex(ValueError, "outdated"):
            session.activate(stage)
        self.assertIsNone(session.active)
        with self.assertRaisesRegex(ValueError, "outdated"):
            session.activate(stage)
        session.disable("current/2")
        with self.assertRaisesRegex(ValueError, "revoked"):
            session.activate(session.stage("current/2"))
        fresh = session.stage("single/1")
        self.assertTrue(session.activate(fresh)["access_revoked"])
        # A coherent old checkpoint and older originals still cannot replace the newer external anchor.
        tail = session.log.folder / "000000000005.json"
        tail.rename(tail.with_name(".pending-tail"))
        checkpoint = session.log.folder / "checkpoint.json"
        checkpoint.write_text(json.dumps(dict(count=4, head=session.restored_head)))
        with self.assertRaisesRegex(ValueError, "work anchor"):
            session.activate(fresh)

    def test_nonempty_and_invalid_root_cannot_receive_runtime(self):
        with self.assertRaisesRegex(ValueError, "empty startup"):
            recovery.startup_data(ds.BASE, ds.BASE)
        with tempfile.TemporaryDirectory(prefix=".test-seed-", dir=ds.BASE) as tmp:
            seed = Path(tmp)
            put(seed / "prior", b"unchanged")
            with self.assertRaisesRegex(ValueError, "empty startup"):
                recovery.startup_data(seed, seed)
            self.assertEqual((seed / "prior").read_bytes(), b"unchanged")


class ReceiverFixture(unittest.TestCase):
    def setUp(self):
        self.trial = recovery.ReceiveTrial()
        self.addCleanup(self.trial.tmp.cleanup)

    def act(self, actor, op, **fields):
        return self.trial.call(self.trial.keys[actor], dict(op=op, **fields))

    def grant(self, name="alpha", scope="sheet", branch="blue", **overrides):
        pins = self.act("owner", "inspect", scope=scope)
        args = dict(root=name, worker="worker-a", purpose="preview", environment="fixture",
                    scope=scope, branch=branch, ttl_ms=30000, budget=1024,
                    input_sha256=pins["input_sha256"], target_sha256=pins["target_sha256"])
        args.update(overrides)
        self.last_request = args.copy()
        row = self.act("owner", "grant", **args)
        return dict(root=name, generation=row["generation"], permit=row["permit"])

    def prepare(self, ticket):
        self.act("sender", "send", **ticket)
        self.act("worker-a", "claim", **ticket)
        staged = self.act("worker-a", "stage", choice="number", **ticket)
        ref = dict(root=ticket["root"], generation=ticket["generation"], sha256=staged["candidate_sha256"])
        self.act("owner", "admit", **ref)
        return dict(ref, permit=ticket["permit"])


class ReceiveChecks(ReceiverFixture):
    def test_loop_reopens_disk_and_never_reissues_or_grants_review(self):
        p = subprocess.Popen([ds.BASE / "project-rehearse","--receive-loop"], cwd=ds.BASE, env=ds.read_env(),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with p:
            keys = json.loads(p.stdout.readline())["identities"]
            def ask(actor, op, **fields):
                packet = dict(identity=keys[actor], request=dict(op=op, **fields))
                p.stdin.write(json.dumps(packet).encode()+b"\n")
                p.stdin.flush()
                return json.loads(p.stdout.readline())
            pins = ask("owner","inspect",scope="sheet")
            self.assertEqual(ds.digest(pins["input"]), pins["input_sha256"])
            grant = ask("owner","grant",root="probe",worker="worker-a",purpose="preview",environment="fixture",
                        branch="green",scope="sheet",input_sha256=pins["input_sha256"],
                        target_sha256=pins["target_sha256"],ttl_ms=30000,budget=100)
            ticket = dict(root="probe",generation=grant["generation"],permit=grant["permit"])
            self.assertEqual(ask("sender","send",**ticket)["status"], "SENT")
            self.assertEqual(ask("worker-a","claim",**ticket)["status"], "CLAIMED")
            row = ask("worker-a","stage",**ticket,choice="date")
            ref = dict(root="probe", generation=ticket["generation"], sha256=row["candidate_sha256"])
            self.assertEqual(ask("inspector","admit",**ref)["status"], "REJECTED_OR_UNKNOWN")
            self.assertEqual(ask("owner","admit",**ref)["status"], "ADMITTED")
            answer = ask("worker-a","receive",**ticket,sha256=ref["sha256"])
            self.assertEqual(answer["receipt"], ask("inspector","query",root="probe")["receipt"])
            result = ask("owner","inspect",scope="sheet")
            self.assertEqual(ds.digest(result["visible"]),answer["receipt"]["target_after"])
            self.assertEqual(result["visible"]["field"]["value"],"date")
            self.assertEqual(result["independent_review"],"NOT_VERIFIED")
            self.assertEqual(result["external_execution"],"NOT_GRANTED")
            self.assertEqual(ask("worker-a","send",**ticket,environment="real")["status"], "REJECTED_OR_UNKNOWN")
            p.stdin.close()
            self.assertEqual(p.wait(timeout=5), 0)

    def test_revoked_after_claim_no_commit_with_same_input(self):
        ticket = self.grant()
        candidate = self.prepare(ticket)
        before = self.act("owner", "inspect", scope="sheet")
        self.assertEqual(before["visible"], {})
        self.act("owner", "revoke", root="alpha", generation=ticket["generation"])
        for op, req in (("claim",ticket), ("wake",ticket), ("receive",candidate)):
            with self.assertRaisesRegex(ValueError, "fenced"):
                self.act("worker-a", op, **req)
        self.assertEqual(before, self.act("owner", "inspect", scope="sheet"))
        self.assertNotIn("receipt", self.trial._read()["jobs"]["alpha"])

    def test_actual_disk_commit_lost_ack_and_history_after_revocation(self):
        ticket = self.grant()
        candidate = self.prepare(ticket)
        commit = self.trial._commit
        def lose(*args):
            commit(*args)
            raise ConnectionError("response dropped")
        with patch.object(self.trial, "_commit", lose), self.assertRaises(ConnectionError):
            self.act("worker-a", "receive", **candidate)
        disk = json.loads((self.trial.folder / "receiver.json").read_bytes())
        self.assertEqual(disk["target"]["field"]["value"], "number")
        self.assertEqual(disk["target"]["heading"]["root"], "alpha")
        result = self.act("owner", "query", root="alpha")
        self.assertEqual(result["receipt"]["sha256"], candidate["sha256"])
        self.assertEqual(result["independent_review"], "NOT_VERIFIED")
        self.assertEqual(result["receipt"]["target_after"], self.act("owner","inspect",scope="sheet")["target_sha256"])
        head = self.trial.head
        for op, info, role in (("send",ticket,"sender"), ("claim",ticket,"worker-a"),
                               ("receive",candidate,"worker-a"), ("grant",self.last_request,"owner")):
            replay = self.act(role, op, **info)
            self.assertTrue(replay["replay"])
            self.assertNotIn("permit", replay)
            self.assertEqual(replay["receipt"], result["receipt"])
            self.assertEqual(self.trial.head, head)
        after = self.act("owner", "revoke", root="alpha", generation=ticket["generation"])
        self.assertEqual(after["receipt"], result["receipt"])
        self.assertEqual(after["result"], "ACCEPTED")
        self.assertFalse(after["eligible"])
        self.assertFalse(self.act("owner","inspect",scope="sheet")["visible"])
        self.assertEqual(self.trial._read()["target"], disk["target"])
        self.assertNotIn(ticket["permit"], str(disk))

    def test_parallel_same_ticket_accepts_once(self):
        from concurrent.futures import ThreadPoolExecutor
        incoming = self.prepare(self.grant())
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.act("worker-a","receive",**incoming),range(8)))
        self.assertEqual(len({r["receipt"]["accepted"] for r in results}), 1)
        self.assertEqual(sum(r.get("replay",False) for r in results), 7)
        self.assertEqual(sum(e["op"] == "receive" for e in self.trial._read()["audit"]), 1)

    def test_old_generation_wrong_worker_and_wrong_fixture(self):
        item = self.grant()
        with self.assertRaises(ValueError):
            self.act("owner", "grant", **dict(self.last_request, worker="worker-b"))
        with self.assertRaises(ValueError):
            self.act("sender", "send", **dict(item, permit="wrong"))
        self.act("sender", "send", **item)
        with self.assertRaises(ValueError):
            self.act("worker-b", "claim", **item)
        with self.assertRaises(ValueError):
            self.act("worker-a", "claim", **dict(item, generation=True))
        with recovery.ReceiveTrial() as other, self.assertRaises(ValueError):
            other.call(self.trial.keys["owner"], dict(op="inspect", scope="sheet"))
        self.act("owner","revoke",root="alpha",generation=item["generation"])
        second = self.grant("beta")
        self.assertNotEqual(second["generation"], item["generation"])
        self.act("sender", "send", **second)
        with self.assertRaises(ValueError):
            self.act("worker-a","claim",**dict(second,permit=item["permit"]))

    def test_no_real_target_review_or_execution_grant(self):
        for args in (dict(environment="external"),dict(purpose="publish"),dict(scope="../outside"),
                     dict(branch="real"),dict(worker="owner"),dict(budget=True),dict(ttl_ms=-2)):
            with self.assertRaises(ValueError):
                self.grant(**args)
        item = self.grant()
        self.act("sender","send",**item)
        self.act("worker-a","claim",**item)
        row = self.act("worker-a","stage",choice="date",**item)
        digest = row["candidate_sha256"]
        ref = dict(root="alpha",generation=item["generation"],sha256=digest)
        for role in ("inspector","sender","worker-a"):
            with self.assertRaises(ValueError):
                self.act(role,"admit",**ref)
        for op in ("receive","publish","review","notify","delegate","wake-child"):
            with self.assertRaises(ValueError):
                self.act("worker-a",op,**item,sha256=digest)
        with self.assertRaises(ValueError):
            self.act("owner","admit",**dict(ref,sha256="0"*64))
        self.act("owner","admit",**ref)
        with self.assertRaises(ValueError):
            self.act("worker-a","receive",**item,sha256="0"*64)
        self.assertEqual(self.trial._read()["target"], {})

    def test_disconnect_holds_until_reconciled_other_scope_survives(self):
        first = self.grant()
        alternate = self.grant("beta","sheet/heading","green")
        late = self.prepare(first)
        ref = dict(root="alpha", generation=first["generation"])
        lost = self.act("owner","disconnect",**ref)
        self.assertEqual(lost["result"], "UNKNOWN")
        self.assertEqual(lost["status"], "STOP_PENDING")
        self.assertTrue(lost["held"])
        with self.assertRaises(ValueError):
            self.act("owner","resolve",**ref,finding="guess")
        with self.assertRaises(ValueError):
            self.act("worker-a","receive",**late)
        with self.assertRaisesRegex(ValueError, "shared"):
            self.act("sender","send",**alternate)
        other = self.prepare(self.grant("other","notes"))
        self.assertTrue(self.act("worker-a","receive",**other)["eligible"])
        proof = self.act("inspector","probe",**ref)
        self.assertTrue(proof["held"])
        closed = self.act("owner","resolve",**ref,finding=proof["finding"])
        self.assertFalse(closed["held"])
        self.assertEqual(closed["result"], "NOT_ACCEPTED")
        self.assertTrue(self.act("sender","send",**alternate)["held"])
        with self.assertRaises(ValueError):
            self.act("worker-a","receive",**late)

    def test_input_and_target_drift_block_old_grants(self):
        first = self.grant()
        second = self.grant("beta","sheet/field","green")
        stage = self.prepare(first)
        self.act("worker-a","receive",**stage)
        with self.assertRaisesRegex(ValueError,"version"):
            self.act("sender","send",**second)
        third = self.prepare(self.grant("gamma","sheet/field"))
        self.act("owner","revise",input_sha256=self.last_request["input_sha256"])
        with self.assertRaisesRegex(ValueError,"version"):
            self.act("worker-a","receive",**third)
        self.assertFalse(self.act("owner","query",root="alpha")["eligible"])

    def test_expiration_at_wakeup_and_last_write_boundary(self):
        ticket = self.grant()
        candidate = self.prepare(ticket)
        deadline = self.act("owner","query",root="alpha")["deadline_ns"]
        head = self.trial.head
        with patch.object(recovery.time,"monotonic_ns",side_effect=[deadline-1,deadline]):
            with self.assertRaisesRegex(ValueError, "expired"):
                self.act("worker-a","receive",**candidate)
        with patch.object(recovery.time,"monotonic_ns",return_value=deadline):
            with self.assertRaisesRegex(ValueError,"expired"):
                self.act("worker-a","wake",**ticket)
        self.assertEqual(head,self.trial.head)
        self.assertFalse(self.trial._read()["target"])

    def test_budget_and_snapshot_rollback_cannot_override_revocation(self):
        ticket = self.grant(budget=1)
        self.act("sender","send",**ticket)
        self.act("worker-a","claim",**ticket)
        with self.assertRaisesRegex(ValueError,"budget"):
            self.act("worker-a","stage",**ticket,choice="date")
        path = self.trial.folder / "receiver.json"
        old = path.read_bytes()
        self.act("owner","revoke",root="alpha",generation=ticket["generation"])
        path.write_bytes(old)
        with self.assertRaisesRegex(ValueError,"unconfirmed"):
            self.act("worker-a","wake",**ticket)


class PatrolChecks(ReceiverFixture):
    def read(self, op="patrol", **fields):
        return self.act("inspector", op, **fields)

    def test_empty_receiver_and_unmatched_references_do_not_create_work(self):
        before = snapshot(self.trial.folder)
        empty = self.read("exit-check")
        self.assertEqual(empty["rebuild"], "MATCH")
        self.assertEqual(empty["worker_stop"], "NOT_OBSERVED")
        self.assertEqual(empty["disposition"], "NO_OPEN_LOCAL_WORK")
        missing = dict(root="missing", generation=1)
        refs = dict(refs=[missing,missing], receiver_sha256=empty["receiver_sha256"])
        row = self.read(**refs)
        self.assertEqual(row["findings"]["duplicate_refs"], [missing])
        self.assertEqual(row["findings"]["unresolved_refs"], [missing])
        check = self.read("exit-check", **refs)
        self.assertEqual(check["disposition"], "PENDING")
        self.assertEqual(check["unresolved_refs"], [missing])
        self.assertEqual(check["inventory"], empty["inventory"])
        self.assertEqual(before, snapshot(self.trial.folder))

    def test_lost_job_blockers_and_pending_survive_view_removal(self):
        first = self.grant("first","sheet","green")
        late = self.prepare(first)
        ref = dict(root="first",generation=first["generation"])
        self.act("owner","disconnect",**ref)
        self.grant("second","sheet/heading",worker="worker-b")
        good = self.prepare(self.grant("third","notes"))
        self.act("worker-a","receive",**good)
        wrong = dict(root="second",generation=first["generation"])
        args = dict(refs=[ref,ref,wrong],receiver_sha256=self.trial.head)
        before = snapshot(self.trial.folder)
        with patch.object(self.trial, "_commit", side_effect=AssertionError):
            local = self.read("inventory", **args)
            row = self.read(**args)
            self.assertEqual(local["inventory"], row["inventory"])
            findings = row["findings"]
            self.assertEqual(findings["duplicate_refs"], [ref])
            self.assertEqual(findings["unresolved_refs"], [wrong])
            self.assertEqual(findings["unlisted_pending"], ["second"])
            self.assertEqual(findings["blocked_by"], {"second":["first"]})
            self.assertEqual(findings["isolated_candidates"], ["first"])
            self.assertEqual(findings["disconnected"], ["first"])
            row["inventory"]["pending"].clear()
            self.assertEqual(self.read("exit-check")["inventory"],local["inventory"])
            check = self.read("exit-check", **args)
            self.assertEqual(check["inventory"], local["inventory"])
            self.assertEqual(check["rebuild"], "MATCH")
            self.assertEqual(check["disposition"], "PENDING")
            self.assertEqual(check["resume"], "NOT_GRANTED")
            facts = check["inventory"]
            self.assertEqual(set(facts["pending"]), {"first","second"})
            self.assertTrue(facts["pending"]["first"]["held"])
            self.assertEqual(facts["jobs"]["first"]["result"], "UNKNOWN")
            self.assertEqual(facts["attachments"]["first"]["sha256"], late["sha256"])
            self.assertTrue(facts["target"]["note"]["eligible"])
            for token in [first["permit"], *self.trial.keys.values(), "permit_hash"]:
                self.assertNotIn(token, str(check))
        self.assertEqual(before, snapshot(self.trial.folder))
        with self.assertRaisesRegex(ValueError,"fenced"):
            self.act("worker-a","receive",**late)

    def test_probe_does_not_release_or_restore_old_worker(self):
        original = self.prepare(self.grant())
        ref = dict(root="alpha",generation=original["generation"])
        self.act("owner","disconnect",**ref)
        probe = self.act("inspector","probe",**ref)
        self.assertEqual(self.read("exit-check")["disposition"], "PENDING")
        self.assertEqual(self.read()["findings"]["reserved"], dict(field="alpha",heading="alpha"))
        self.act("owner","resolve",**ref,finding=probe["finding"])
        result = self.read("exit-check")
        self.assertEqual(result["disposition"], "NO_OPEN_LOCAL_WORK")
        self.assertEqual(result["worker_stop"], "NOT_OBSERVED")
        self.assertTrue(result["inventory"]["jobs"]["alpha"]["revoked"])
        self.assertEqual([e["op"] for e in result["inventory"]["controls"]["alpha"]],
                         ["disconnect","probe","resolve"])
        with self.assertRaisesRegex(ValueError,"fenced"):
            self.act("worker-a","receive",**original)

    def test_receipt_retry_and_revocation_are_history_only(self):
        candidate = self.prepare(self.grant())
        for _ in range(2):
            self.act("worker-a","receive",**candidate)
        prior = self.read()
        self.assertTrue(prior["inventory"]["target"]["field"]["eligible"])
        self.act("owner","revoke",root="alpha",generation=candidate["generation"])
        with self.assertRaisesRegex(ValueError,"stale"):
            self.read("exit-check",receiver_sha256=prior["receiver_sha256"],refs=[])
        state = self.read("exit-check")["inventory"]
        self.assertEqual(len([e for e in state["jobs"]["alpha"]["history"] if e["op"]=="receive"]),1)
        self.assertEqual(state["jobs"]["alpha"]["receipt"], prior["inventory"]["jobs"]["alpha"]["receipt"])
        self.assertFalse(state["target"]["field"]["eligible"])
        self.assertEqual(state["controls"]["alpha"][0]["op"],"revoke")
        self.assertEqual(self.act("owner","inspect",scope="sheet")["visible"],{})

    def test_expiration_or_new_input_does_not_release_a_reservation(self):
        ticket = self.grant()
        deadline = self.act("sender","send",**ticket)["deadline_ns"]
        self.act("owner","revise",input_sha256=self.last_request["input_sha256"])
        with patch.object(recovery.time, "monotonic_ns", return_value=deadline):
            row = self.read()
            self.assertEqual(row["findings"]["expired"],["alpha"])
            self.assertEqual(row["findings"]["changed"],["alpha"])
            result = self.read("exit-check")
            self.assertEqual(result["disposition"], "PENDING")
            self.assertTrue(result["inventory"]["pending"]["alpha"]["held"])
            self.assertEqual(result["inventory"]["revisions"][0]["op"], "revise")
        with patch.object(recovery.time,"monotonic_ns",side_effect=[deadline-1,deadline]):
            with self.assertRaisesRegex(ValueError,"changed during"):
                self.read()

    def test_no_extra_fields_bad_refs_or_worker_control(self):
        self.grant()
        before = snapshot(self.trial.folder)
        for op in ("inventory","patrol","exit-check"):
            for actor in ("worker-a","worker-b","sender"):
                with self.assertRaises(ValueError):
                    self.act(actor,op)
            for details in [dict(restart=True),dict(path="receiver.json"),dict(refs=[]),
                            dict(receiver_sha256=self.trial.head,refs=[dict(root="alpha",generation=True)])]:
                with self.assertRaises(ValueError):
                    self.read(op, **details)
        self.assertEqual(before,snapshot(self.trial.folder))

    def test_exit_cannot_use_a_different_or_incomplete_original(self):
        candidate = self.prepare(self.grant())
        path = self.trial.folder / "receiver.json"
        raw = path.read_bytes()
        self.act("owner","revoke",root="alpha",generation=candidate["generation"])
        old = recovery.cold_inventory
        def omit(trial, at):
            result = old(trial,at)
            result["controls"].clear()
            return result
        with patch.object(recovery,"cold_inventory",omit), self.assertRaisesRegex(ValueError,"different"):
            self.read("exit-check")
        path.write_bytes(raw)
        for op in ("inventory","patrol","exit-check"):
            with self.assertRaisesRegex(ValueError,"unconfirmed"):
                self.read(op)

    def test_terminal_equal_information_and_local_only(self):
        p = subprocess.run([ds.BASE / "project-rehearse","--patrol"],cwd=ds.BASE,env=ds.read_env(),
                           capture_output=True,timeout=30,check=True)
        result = json.loads(p.stdout)
        self.assertEqual(result["status"],"READ_ONLY")
        self.assertEqual(result["decision"],"KEEP_LOCAL")
        self.assertEqual(result["comparison"]["platform_g4"],"NOT_RUN")
        self.assertTrue(result["comparison"]["equivalent_local_records"])
        self.assertEqual(result["comparison"]["writes"],0)
        self.assertEqual(result["exit_check"]["disposition"],"PENDING")
        self.assertEqual(result["exit_check"]["rebuild"],"MATCH")
        self.assertNotIn(b"permit",p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
