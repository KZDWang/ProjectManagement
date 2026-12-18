"""Exercise the CLI in disposable repositories."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

CLT_GIT = Path("/Library/Developer/CommandLineTools/usr/bin/git")
GIT = CLT_GIT if CLT_GIT.is_file() else "/usr/bin/git"
WHEN = "2026-01-02T03:04:05Z"


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def git(path, *args):
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(path)}
    return subprocess.check_output(
        [GIT, "-c", "core.hooksPath=/dev/null", "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", *args], cwd=path, env=env)


class StatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=BASE, prefix=".test-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cli = self.base / "status"
        self.receipt = self.base / "latest.json"
        shutil.copy2(BASE / "status", self.cli)
        shutil.copy2(BASE / "devstatus.py", self.base)
        self.binding = {"project": "sample", "change": "C"}
        write(self.base / "binding.json", self.binding)
        self.repos = {}
        for name, version in [("R1", "A"), ("R2", "X")]:
            root = self.base / name
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            (root / "input.txt").write_text(version)
            git(root, "add", "input.txt")
            git(root, "commit", "-qm", version)
            self.repos[name] = {"root": name}
        self.change = {"requires": ["R1", "R2"], "target": "demo", "records": "latest.json"}
        self.register()
        self.file = self.base / "R1/input.txt"

    def register(self):
        write(self.base / "projects.json", {
            "sample": {"repositories": self.repos, "changes": {"C": self.change}}})

    def query(self, *args, error=False, **options):
        result = subprocess.run([self.cli, *args], capture_output=True, text=True, **options)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr + result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data["schema"], "devstatus/1")
        self.assertEqual("error" in data, error)
        return data

    def key(self, scope="workspace"):
        return self.query()["workspace"]["task_input_sha256" if scope == "task" else "input_sha256"]

    def record(self, scope="workspace", verdict="PASS"):
        start = self.key(scope)
        self.assertEqual(self.file.read_text() + (self.base / "R2/input.txt").read_text(), "AX")

        def evidence(name, raw):
            (self.base / name).write_bytes(raw)
            return {"scope": scope, "input_sha256": start, "evidence": name,
                    "evidence_sha256": hashlib.sha256(raw).hexdigest()}

        data = {**self.binding, "verification": {
            "verdict": verdict, "suite": "pair", "tested_at": WHEN,
            **evidence("pair.log", f"pair AX: {verdict}\n".encode()), "end_input_sha256": self.key(scope)},
            "decision": {"id": "D7", "state": "PAUSED", "decided_at": WHEN},
            "runtime": {"target": "demo", "observed_at": WHEN,
                        **evidence("demo.log", b"demo: build-AX\n"),
                        "build_sha256": hashlib.sha256(b"build-AX").hexdigest()}}
        write(self.receipt, data)
        return data

    def test_two_repos_two_dirty_edits_and_new_commit(self):
        record = self.record()
        initial = self.query()
        self.assertEqual(initial["verification"]["applicability"], "MATCH")
        self.assertEqual(initial["verification"]["evidence_status"], "MATCH")
        self.assertEqual(initial["runtime"]["last_observation"]["applicability"], "MATCH")
        self.assertEqual(initial["runtime"]["live"], "UNKNOWN")
        self.assertIsNone(initial["workspace"]["task_input_sha256"])
        self.assertEqual(initial["workspace"]["coverage"]["task"], "UNSCOPED")
        self.assertEqual([r["id"] for r in initial["workspace"]["repositories"]], ["R1", "R2"])
        states = []
        for value in ["dirty one", "dirty two", None]:
            if value:
                self.file.write_text(value)
            else:
                git(self.file.parent, "commit", "-qam", "B")
            row = self.query()
            self.assertEqual(row["verification"]["verdict"], "PASS")
            self.assertEqual(row["verification"]["applicability"], "STALE")
            self.assertEqual(row["runtime"]["last_observation"]["applicability"], "STALE")
            self.assertEqual(row["runtime"]["live"], "UNKNOWN")
            self.assertEqual(row["decision"], record["decision"])
            states.append(row["workspace"])
        self.assertEqual(len({r["input_sha256"] for r in states}), 3)
        heads = [r["repositories"][0]["head_sha"] for r in states]
        self.assertEqual(heads[0], heads[1])
        self.assertNotEqual(heads[1], heads[2])

    def test_other_repo_untracked_staging_and_deletion(self):
        other = self.base / "R2"
        (other / ".gitignore").write_text("ignored.tmp\n")
        initial = self.key()
        (other / "ignored.tmp").write_text("excluded by git")
        self.assertEqual(self.key(), initial)
        (other / "unused.tmp").write_text("not excluded")
        self.assertNotEqual(self.key(), initial)
        (other / "unused.tmp").unlink()
        note = other / "notes with spaces.md"
        note.write_text("one")
        first = self.key()
        self.assertNotEqual(first, initial)
        note.write_text("two")
        self.assertNotEqual(self.key(), first)
        note.unlink()
        self.assertEqual(self.key(), initial)
        self.file.write_text("staged")
        git(self.file.parent, "add", "input.txt")
        self.file.write_text("A")
        self.assertNotEqual(self.key(), initial)
        before = self.key()
        (other / "input.txt").unlink()
        self.assertNotEqual(self.key(), before)

    def test_missing_failed_and_unstable(self):
        row = self.query()
        self.assertEqual(row["verification"]["verdict"], "MISSING")
        self.assertEqual(row["decision"]["state"], "UNKNOWN")
        self.assertIsNone(row["runtime"]["last_observation"])
        self.assertFalse(self.receipt.exists())
        self.record(verdict="FAIL")
        self.assertEqual(self.query()["verification"]["applicability"], "MATCH")
        self.file.write_text("B")
        failed = self.query()["verification"]
        self.assertEqual((failed["verdict"], failed["applicability"]), ("FAIL", "STALE"))
        self.file.write_text("A")
        data = self.record()
        data["verification"].update(verdict="PASS", end_input_sha256="a" * 64)
        write(self.receipt, data)
        self.assertEqual(self.query()["verification"]["applicability"], "UNSTABLE")

    def test_reject_wrong_scope_or_missing_member(self):
        data = self.record()
        self.query("--project", "other", error=True)
        write(self.receipt, {**data, "change": "other"})
        self.query(error=True)
        data["runtime"]["target"] = "wrong-target"
        write(self.receipt, data)
        self.query(error=True)
        self.receipt.write_text('{"project":"sample","change":"C","change":"C"}')
        self.query(error=True)
        self.receipt.unlink()
        (self.base / "R2").rename(self.base / "absent")
        self.query(error=True)
        (self.base / "R2").symlink_to(self.file.parent)
        self.query(error=True)

    def test_passive_and_bound_independently_of_cwd(self):
        self.record()

        def inventory():
            return {str(p): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                    for p in self.base.rglob("*") if p.is_file()}

        before = inventory()
        first = self.query(cwd=self.base / "R1")
        env = dict(os.environ, GIT_DIR=str(self.base / "R2/.git"), PM_ALLOWED_PROJECT="other")
        self.assertEqual(first, self.query(cwd=self.base / "R2", env=env))
        self.assertEqual(before, inventory())

    @unittest.skipUnless(shutil.which("node"), "optional offline Node.js reader unavailable")
    def test_offline_readers_agree_on_current_evidence(self):
        self.change["scope"] = {"R1": ["input.txt"], "R2": ["input.txt"]}
        self.register()
        reader = """
            const raw = require("node:child_process").execFileSync(process.argv[1]);
            const {workspace, verification: v, decision, runtime} = JSON.parse(raw);
            const observed = runtime.last_observation;
            const usable = row => row?.applicability === "MATCH" && row.evidence_status === "MATCH";
            console.log(JSON.stringify([workspace.input_sha256, workspace.task_input_sha256,
                v.verdict === "PASS" && usable(v), decision.state, usable(observed), runtime.live]));
        """

        def compare(case, current_pass, decision, current_observation):
            with self.subTest(case=case):
                row = self.query(cwd=self.base / "R1")
                view, v, runtime = row["workspace"], row["verification"], row["runtime"]
                obs = runtime["last_observation"] or {}
                python = [view["input_sha256"], view["task_input_sha256"],
                          (v["verdict"], v["applicability"], v.get("evidence_status")) == ("PASS", "MATCH", "MATCH"),
                          row["decision"]["state"],
                          (obs.get("applicability"), obs.get("evidence_status")) == ("MATCH", "MATCH"),
                          runtime["live"]]
                node = json.loads(subprocess.check_output(
                    ["node", "-e", reader, self.cli], cwd=self.base / "R2", timeout=20,
                    env={"PATH": os.environ["PATH"], "HOME": str(self.base),
                         "TMPDIR": str(self.base) + os.sep}))
                self.assertEqual(python, node)
                self.assertEqual(python[2:], [current_pass, decision, current_observation, "UNKNOWN"])

        compare("no receipt", False, "UNKNOWN", False)
        data = self.record("task")
        data["runtime"].update(scope="workspace", input_sha256=self.key())
        write(self.receipt, data)
        compare("historical build, still paused", True, "PAUSED", True)
        (self.base / "R2/extra.txt").write_text("outside the task")
        compare("workspace changed", True, "PAUSED", False)
        self.file.write_text("B")
        compare("task changed", False, "PAUSED", False)
        self.file.write_text("A")
        (self.base / "pair.log").unlink()
        compare("matching inputs, missing evidence", False, "PAUSED", False)
        self.record(verdict="FAIL")
        compare("current failed test", False, "PAUSED", True)

    def test_secondary_repo_alone_invalidates_joint_evidence(self):
        self.record()
        other = self.base / "R2/input.txt"
        other.write_text("Y")
        self.assertEqual(self.query()["verification"]["applicability"], "STALE")
        other.write_text("X")
        self.assertEqual(self.query()["verification"]["applicability"], "MATCH")
        self.change["requires"] = ["R1"]
        self.register()
        self.assertEqual(self.query()["verification"]["applicability"], "STALE")

    def test_task_and_workspace_receipts_are_independent(self):
        self.change["scope"] = {"R1": ["input.txt", "docs/"], "R2": ["input.txt"]}
        self.register()
        self.query(error=True)
        note = self.base / "R1/docs/new.md"
        note.parent.mkdir()
        note.write_text("first")
        data = self.record("task")
        old = self.query()["workspace"]
        self.assertEqual(old["coverage"]["task"], "FULL")
        data["runtime"].update(scope="workspace", input_sha256=old["input_sha256"])
        write(self.receipt, data)
        (self.base / "R2/unrelated.md").write_text("outside task")
        outside = self.query()
        view = outside["workspace"]
        self.assertEqual(view["coverage"], {
            "workspace": "FULL", "files": 4, "untracked": 2, "task": "PARTIAL",
            "task_files": 3, "task_untracked": 1, "unattributed_untracked": 1,
            "has_unattributed_untracked": True})
        self.assertNotEqual(view["input_sha256"], old["input_sha256"])
        self.assertEqual(view["task_input_sha256"], old["task_input_sha256"])
        self.assertEqual(outside["verification"]["applicability"], "MATCH")
        self.assertEqual(outside["runtime"]["last_observation"]["applicability"], "STALE")
        (note.parent / "auto-discovered.cjs").write_text("second")
        inside = self.query()
        for field in ("input_sha256", "task_input_sha256"):
            self.assertNotEqual(inside["workspace"][field], view[field])
        self.assertEqual(inside["verification"]["applicability"], "STALE")
        note.unlink()
        note.symlink_to(self.file)
        self.query(error=True)

    def test_untracked_path_permissions_and_bytes(self):
        f = self.base / "R1/new\nfile-\u03bb"
        f.write_bytes(b"\x00a")
        f.chmod(0o600)
        keys = [self.key()]
        f.chmod(0o640)
        keys.append(self.key())
        f = f.rename(f.parent / "new\nname")
        keys.append(self.key())
        f.write_bytes(b"\x00b")
        keys.append(self.key())
        self.assertEqual(len(set(keys)), 4)

    def test_unavailable_or_confused_scope(self):
        data = self.record()
        data["verification"]["scope"] = "task"
        write(self.receipt, data)
        self.query(error=True)
        self.change["scope"] = {"R1": ["input.txt"]}
        self.register()
        self.query(error=True)
        self.change["scope"]["R2"] = None
        self.register()
        self.query(error=True)
        self.change["scope"]["R2"] = ["input.txt"]
        self.register()
        self.assertEqual(self.query()["verification"]["applicability"], "STALE")
        self.record("task")
        (self.base / "R2/input.txt").write_text("Y")
        self.assertEqual(self.query()["verification"]["applicability"], "STALE")

    def test_evidence_missing_changed_or_linked(self):
        self.record()
        log = self.base / "pair.log"
        log.unlink()
        (self.base / "demo.log").write_bytes(b"replacement")
        answer = self.query()
        check, observed = answer["verification"], answer["runtime"]["last_observation"]
        self.assertEqual(check["verdict"], "PASS")
        self.assertEqual(check["evidence_status"], "MISSING")
        self.assertEqual(observed["evidence_status"], "MISMATCH")
        for row in (check, observed):
            self.assertEqual(row["applicability"], "UNKNOWN")
        log.symlink_to(self.file)
        self.query(error=True)

    def test_fractional_times_offsets_and_empty_evidence(self):
        data = self.record()
        test = data["verification"]
        for digits in ("5", "12", "123", "1234", "12345", "123456", "123456789"):
            test["tested_at"] = "2026-01-02T03:04:05." + digits + "Z"
            write(self.receipt, data)
            self.assertEqual(self.query()["verification"]["tested_at"], test["tested_at"])
        for offset in ("+00:60", "-12:99", "+24:00"):
            test["tested_at"] = "2026-01-02T03:04:05" + offset
            write(self.receipt, data)
            self.assertIn("timestamp", self.query(error=True)["error"])
        test["tested_at"] = WHEN
        (self.base / test["evidence"]).write_bytes(b"")
        test["evidence_sha256"] = hashlib.sha256(b"").hexdigest()
        write(self.receipt, data)
        result = self.query()
        self.assertNotIn(str(self.base), json.dumps(result))
        self.assertEqual(result["verification"]["evidence_status"], "EMPTY")
        self.assertEqual(result["verification"]["applicability"], "UNKNOWN")

    def test_invalid_receipt(self):
        data = self.record()
        write(self.receipt, {**data, "project": "wrong"})
        self.query(error=True)
        for key, value in (("scope", None), ("scope", "auto"), ("tested_at", "2999-01-01T00:00:00Z"),
                           ("tested_at", "2026-01-02"), ("evidence", "../escape"),
                           ("evidence", str(self.file)), ("evidence_sha256", "bad")):
            with self.subTest(key=key, value=value):
                v = dict(data["verification"])
                if value is None:
                    del v[key]
                else:
                    v[key] = value
                write(self.receipt, {**data, "verification": v})
                self.query(error=True)

    def test_receipt_contract_matches_fixture_fields(self):
        schema = json.loads((BASE / "receipt.schema.json").read_bytes())
        data = self.record()
        self.assertEqual(set(data), set(schema["properties"]))
        self.assertEqual(set(self.binding), set(schema["required"]))
        for key in ("verification", "runtime", "decision"):
            block = schema["properties"][key]
            self.assertEqual(set(data[key]), set(block["required"]))
            self.assertEqual(set(data[key]), set(block["properties"]))
            write(self.receipt, {**self.binding, key: data[key]})
            answer = self.query()
            self.assertEqual(answer["verification"]["verdict"], "PASS" if key == "verification" else "MISSING")
            self.assertEqual(answer["runtime"]["last_observation"] is not None, key == "runtime")


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False).result
    if not result.wasSuccessful():
        sys.exit(1)
    if result.skipped or not result.testsRun:
        sys.exit("Incomplete offline verification. Check the selected tests and Node.js on PATH.")
