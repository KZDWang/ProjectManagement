"""Local work history, interruption, role and version boundaries."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import devstatus as ds
import journal
import portfolio_demo


def item(key, kind, text="sample", obj="spec", **extra):
    actor = next(k for k, v in journal.ROLES.items() if kind in v)
    return dict(id=key, kind=kind, object=obj, text=text, actor=actor, **extra)


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = self.root / "portfolio.json"
        self.config = dict(schema="portfolio/1", projects={p: dict(
            root=p, repositories={"app": dict(root="app")}, deny=["private"], changes={
                "X7": dict(requires=["app"], target=p, records="records/test.json")})
            for p in ("alpha", "beta")})
        self.registry.write_text(json.dumps(self.config))
        for p in self.config["projects"]:
            portfolio_demo.init_repo(self.root / p / "app", {})
        self.log = self.open()
        self.view = self.log.show()

    def open(self, project="alpha"):
        return journal.Journal(self.registry, project, "X7")

    def put(self, *args, **kw):
        self.view = self.log.update(self.view["cursor"], item(*args, **kw))
        return self.view


class History(Fixture):
    def test_roles_reopen_undo_and_withdraw(self):
        self.assertFalse(self.log.folder.exists())
        self.put("r", "REGISTER", "public export only")
        self.put("c", "CHOOSE", "try draft")
        self.put("l", "LIMIT", "local only")
        self.put("d", "DECIDE", "use version 2")
        self.put("a", "ATTEMPT", "experiment", outcome="FAILED", evidence="missing item")
        self.put("t", "CHECK", "one test", outcome="PASS", evidence="sample result")
        state = self.open().show()["state"]
        self.assertEqual(state["choices"], {"spec": "c"})
        self.assertEqual(state["decisions"], {"spec": "d"})
        self.assertEqual(state["limits"], {"spec": "l"})
        self.assertEqual(state["execution"], "NOT_GRANTED")
        self.assertEqual(self.open("beta").show()["state"]["history"], [])
        for row in state["history"]:
            ref = row["source"]
            self.assertEqual(ds.load(self.log.folder / ref["file"])[1], ref["sha256"])
        self.put("u", "UNDO", ref="c")
        self.put("w", "WITHDRAW", ref="d")
        self.put("x", "WITHDRAW", ref="l")
        reopened = self.open().show()["state"]
        for group in ("decisions", "choices", "limits"):
            self.assertEqual(reopened[group], {})
        self.assertEqual(reopened["history"][3]["withdrawn_by"], "w")

    def test_wrong_role_and_object_and_duplicate_ids(self):
        r = item("r", "REGISTER")
        self.put("r", "REGISTER")
        for bad in (dict(item("d", "DECIDE"), actor="worker"), item("x", "CHOOSE", obj="other"),
                    item("r", "LIMIT"), item("e", "ATTEMPT", outcome="FAILED", evidence="\ufeff"),
                    item("x", "WITHDRAW", ref="r")):
            with self.assertRaises(ValueError):
                self.log.update(self.view["cursor"], bad)
        self.assertEqual(self.log.update(self.view["cursor"], r)["write"], "ALREADY_RECORDED")
        self.assertEqual(self.log.show()["head"], self.view["head"])

    def test_corrupted_index_is_never_authority(self):
        self.put("r", "REGISTER")
        path = self.log.folder / "index.json"
        for bad, status in ((b'{"approval": true}', "OUTDATED"), (b"{", "DAMAGED")):
            path.write_bytes(bad)
            view = self.open().show()
            self.assertEqual(view["index"], status)
            self.assertEqual(view["state"], self.view["state"])
            self.assertEqual(path.read_bytes(), bad)
            self.log.update(view["cursor"])
            self.assertEqual(self.open().show()["index"], "MATCH")
        (self.log.folder / journal.filename(1)).unlink()
        with self.assertRaisesRegex(ValueError, "truncated"):
            self.log.show()

    def test_prefix_is_incremental_immutable_and_rebuildable(self):
        self.put("g", "REGISTER", writes=["out"])
        self.put("s", "START", input="first")
        saved = journal._PREFIXES[self.log.folder]
        # Simulate a different client appending to the verified prefix.
        self.put("t", "RESULT", ref="s", outcome="FAIL", evidence="missing")
        self.put("v", "REVOKE", ref="s")
        expected = journal.project(self.log.read(), self.view["version"])
        journal._PREFIXES[self.log.folder] = saved
        with patch.object(journal, "validate", wraps=journal.validate) as replay:
            current = self.open().show()
            self.assertEqual(replay.call_count, 2)
            self.assertEqual(current["state"], expected)
            current["state"]["history"][0]["writes"].append("poison")
            current["state"]["history"][0]["source"].clear()
            current["state"]["attempts"]["s"].clear()
            self.assertEqual(self.open().show()["state"], expected)
            self.assertEqual(replay.call_count, 2)
            journal._PREFIXES.pop(self.log.folder)
            self.assertEqual(self.open().show()["state"], expected)
            self.assertEqual(replay.call_count, 6)
        path = self.log.folder / journal.filename(2)
        path.write_bytes(path.read_bytes().replace(b"first", b"other"))
        with self.assertRaisesRegex(ValueError, "invalid work chain"):
            self.open().show()

    def test_warm_clock_transition_expiry_and_rollback(self):
        import datetime
        self.put("g", "REGISTER")
        self.put("l", "LIMIT", action="debug", effective_at="2090-01-01T00:00:00Z",
                 until="2091-01-01T00:00:00Z")
        rows = self.log.read()
        version = self.view["version"]
        original = datetime.datetime
        for year, active in ((2090, True), (2091, False), (2089, False)):
            class Clock(original):
                @classmethod
                def now(cls, tz=None):
                    return original(year, 1, 1, tzinfo=tz)
            with patch.object(journal.dt, "datetime", Clock):
                state = self.log.show()["state"]
                self.assertEqual(state, journal.project(rows, version))
                self.assertEqual(bool(state["limits"]), active)

    def test_optimistic_concurrent_edit(self):
        self.put("r", "REGISTER")
        def attempt(key):
            try:
                return self.open().update(self.view["cursor"], item(key, "CHOOSE"))["write"]
            except ValueError as exc:
                self.assertIn("reopen", str(exc))
                return "CONFLICT"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(attempt, ["a", "b"]), ["APPENDED", "CONFLICT"])
        self.assertEqual(len(self.log.show()["state"]["history"]), 2)

    def test_interrupted_after_original_and_before_index(self):
        self.put("r", "REGISTER")
        original = journal.replace
        def fail(folder, name, value):
            if name == "checkpoint.json":
                raise InterruptedError
            original(folder, name, value)
        with patch.object(journal, "replace", fail), self.assertRaises(InterruptedError):
            self.put("x", "CHOOSE")
        self.assertEqual(self.open().show()["index"], "OUTDATED")
        self.assertEqual(self.put("x", "CHOOSE")["write"], "ALREADY_RECORDED")
        self.assertEqual(len(self.log.update(self.view["cursor"])["state"]["history"]), 2)

    def test_version_change_and_stale_cursor(self):
        self.put("r", "REGISTER")
        self.put("x", "CHOOSE")
        (self.root / "alpha/app/revision").write_text("changed")
        with self.assertRaisesRegex(ValueError, "reopen"):
            self.put("d", "DECIDE")
        state = self.log.show()["state"]
        self.assertEqual(state["history"][1]["applicability"], "STALE")
        self.assertEqual(state["choices"], {})

    def test_scope_edit_does_not_transfer_an_adoption(self):
        self.put("r", "REGISTER", "only PDF")
        self.put("x", "CHOOSE", "fast export")
        self.put("d", "DECIDE", "keep preview")
        with self.assertRaisesRegex(ValueError, "withdraw"):
            self.put("r2", "REGISTER", "all formats")
        self.put("w", "WITHDRAW", ref="d")
        self.put("r2", "REGISTER", "all formats")
        self.assertEqual(self.view["state"]["choices"], {})

    def test_replay_rejects_noncanonical_and_ambiguous_ids(self):
        self.put("A7", "REGISTER")
        for name in ("a7", "A7"):
            with self.assertRaises(ValueError):
                self.put(name, "CHOOSE")
        with self.assertRaises(ValueError):
            self.put("B", "REGISTER", obj="Spec")

    def test_forged_index_does_not_supply_a_decision(self):
        self.put("r", "REGISTER")
        self.put("l", "LIMIT")
        path = self.log.folder / journal.filename(2)
        row = json.loads(path.read_text())
        row["item"]["kind"] = "DECIDE"
        path.write_bytes(journal.encode(row))
        with self.assertRaisesRegex(ValueError, "truncated|replaced"):
            self.log.update(self.view["cursor"])

    def test_first_write_interrupted_before_publication(self):
        with patch.object(journal.os, "replace", side_effect=InterruptedError), self.assertRaises(
                InterruptedError):
            self.put("r", "REGISTER")
        self.assertEqual(self.open().show()["state"]["history"], [])
        self.assertEqual(self.put("r", "REGISTER")["write"], "APPENDED")

    def test_existing_limits_survive_branch_drift_and_old_choice_never_revives(self):
        self.put("r", "REGISTER")
        self.put("l", "LIMIT")
        self.put("a", "CHOOSE")
        self.put("b", "CHOOSE")
        self.put("u", "UNDO", ref="b")
        ds.git(self.root / "alpha/app", "symbolic-ref", "HEAD", "refs/heads/next")
        state = self.open().show()["state"]
        self.assertEqual(state["choices"], {})
        self.assertEqual(state["limits"], {"spec": "l"})
        self.assertEqual(state["history"][1]["applicability"], "STALE")
    def test_cross_layer_reopen_after_lost_acknowledgement(self):
        import test_impact
        f = test_impact.ImpactTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.prepare()
        portfolio_demo.add_receipt(f.base / "samples", f.registry, "templates", "T-01",
                                   "PASS", decision=("PAUSED", "hold"))
        f.freeze()
        def opened():
            return journal.Journal(f.registry, "templates", "T-01")
        log = opened()
        row = log.update(log.show()["cursor"], item("r", "REGISTER"))
        row = log.update(row["cursor"], item("d", "DECIDE", "approve draft only"))
        self.assertEqual(row["handoff"]["checks"]["report"]["verdict"], "PASS")
        fail = item("f", "CHECK", "preview", outcome="FAIL", evidence="blank page")
        original = journal.replace
        def lose_ack(folder, name, value):
            original(folder, name, value)
            if name == "index.json":
                raise InterruptedError
        with patch.object(journal, "replace", lose_ack), self.assertRaises(InterruptedError):
            log.update(row["cursor"], fail)
        (f.repo / "guide.md").write_text("different")
        retry = opened().update(row["cursor"], fail)
        self.assertEqual(retry["write"], "ALREADY_RECORDED")
        self.assertEqual(len(retry["state"]["history"]), 3)
        self.assertEqual(retry["state"]["needs_review"]["decisions"], {"spec": "d"})
        self.assertEqual(retry["handoff"]["control"]["state"], "PAUSED")
        self.assertEqual(retry["handoff"]["checks"]["report"]["verdict"], "BLOCKED")
        self.assertEqual(retry["state"]["execution"], "NOT_GRANTED")

    def test_interleaved_edit_before_publication(self):
        self.put("r", "REGISTER")
        current = self.log.observe
        def drift():
            value = current()
            (self.root / "alpha/app/data").write_text("new")
            return value
        with patch.object(self.log, "observe", drift), self.assertRaisesRegex(
                ValueError, "inputs changed"):
            self.put("x", "CHECK", outcome="PASS", evidence="sample pass")
        self.assertEqual(len(self.log.show()["state"]["history"]), 1)

    def test_event_chain_cannot_be_transplanted(self):
        self.put("r", "REGISTER")
        other = self.open("beta")
        other.folder.mkdir()
        name = journal.filename(1)
        (other.folder / name).write_bytes((self.log.folder / name).read_bytes())
        with self.assertRaisesRegex(ValueError, "chain"):
            other.show()

class Lifecycle(Fixture):
    def test_late_reply_after_reopen_and_unknown_writes(self):
        self.put("o1", "OPEN", obj="task", authority="owner 1")
        self.put("r1", "REGISTER", writes=["out"])
        self.put("try1", "START", input="fixture")
        self.put("stop1", "CLOSE", obj="task", ref="o1", outcome="CANCELLED",
                 evidence="cancelled", authority="owner 1")
        self.assertEqual(self.view["state"]["pending"], ["try1"])
        with self.assertRaises(ValueError):
            self.put("invalid", "REGISTER")
        self.put("o2", "OPEN", obj="task", authority="owner 2")
        self.put("r2", "REGISTER", writes=["out/result"])
        self.put("other", "REGISTER", obj="related", writes=["OUT/result"])
        for obj in ("spec", "related"):
            with self.assertRaisesRegex(ValueError, "unresolved"):
                self.put("try2", "START", obj=obj, input="fixture")
        self.put("reply", "RESULT", ref="try1", outcome="PASS", evidence="identical")
        self.assertFalse(self.view["state"]["history"][-1]["active"])
        self.put("try2", "START", input="fixture")
        state = self.open().show()["state"]
        self.assertEqual(state["opening"], "o2")
        self.assertEqual(state["pending"], ["try2"])
        self.assertEqual(state["attempts"]["try1"]["opening"], "o1")
        self.assertEqual(state["attempts"]["try2"]["goal"], "r2")
        self.assertIsNone(state["attempts"]["try2"]["result"])

    def test_goal_revision_late_failure_and_revoked_source(self):
        import task_context
        self.put("r", "REGISTER", invariants=["two columns"], problem="quoted commas")
        self.put("s", "START", input="first")
        self.put("g", "GOAL", ref="r", stop="no change", next_step="read only",
                 invariants=["two columns"], source_ref="request-1")
        self.put("t", "RESULT", ref="s", outcome="FAIL", evidence="sensitive failure",
                 hypothesis="cache")
        row = self.view["state"]["history"][-1]
        self.assertFalse(row["active"])
        self.assertEqual(row["hypothesis_status"], "UNVERIFIED")
        ask = task_context.ask(self.registry, dict(request="alpha X7 resume"))
        self.assertEqual([i["id"] for i in ask["events"]], ["g"])
        self.put("v", "REVOKE", ref="t")
        for view in (self.open().show(), self.log.show(known_at=row["at"])):
            self.assertNotIn("sensitive failure", json.dumps(view))
        self.assertEqual(self.view["state"]["history"][2]["invariants"], ["two columns"])

    def test_work_times_and_delayed_choice(self):
        self.put("r", "REGISTER", effective_at="2020-01-01T00:00:00Z")
        self.put("new", "CHOOSE", effective_at="2020-01-12T00:00:00Z")
        known = self.view["state"]["history"][-1]["at"]
        self.put("late", "CHOOSE", effective_at="2020-01-10T00:00:00Z")
        past = "2020-01-11T12:00:00Z"
        self.assertEqual(self.log.show(as_of=past, known_at=known)["state"]["choices"], {})
        self.assertEqual(self.log.show(as_of=past)["state"]["choices"], {"spec": "late"})
        self.put("future", "CHOOSE", effective_at="2090-02-12T00:00:00Z",
                 until="2090-02-13T00:00:00Z")
        self.assertEqual(self.view["state"]["choices"], {"spec": "new"})
        self.assertEqual(self.log.show(as_of="2090-02-12T01:00:00Z")["state"]["choices"],
                         {"spec": "future"})
        self.assertFalse(self.log.show(as_of="2090-02-13T00:00:00Z")["state"]["choices"])

    def test_limits_shared_write_and_independent_track(self):
        self.put("r", "REGISTER", writes=["report/date"])
        self.put("dep", "REGISTER", obj="sort", depends_on=["spec"])
        self.put("same", "REGISTER", obj="format", writes=["report"])
        self.put("demo", "REGISTER", track="demo", writes=["preview"])
        self.put("l", "LIMIT", action="debug", track="demo")
        with self.assertRaisesRegex(ValueError, "restricted"):
            self.put("s", "START", input="v", track="demo")
        self.put("c", "CHOOSE", track="demo")
        self.put("w", "WITHDRAW", ref="r", authority="withdraw date")
        self.assertEqual(self.view["state"]["blocked"], {"sort": "r", "format": "r"})
        self.assertEqual(self.view["state"]["choices"], {"demo/spec": "c"})
        self.put("u", "WITHDRAW", track="demo", ref="l")
        self.put("s", "START", input="v", track="demo")
        (self.root / "alpha/app/change").write_text("drift")
        self.view = self.open().show()
        self.put("end", "RESULT", ref="s", track="demo", outcome="FAIL", evidence="missing")
        self.assertEqual(self.view["state"]["history"][-1]["applicability"], "STALE")

    def test_scheduled_controls_use_the_attempt_time_and_original_opening(self):
        later = "2090-01-01T00:00:00Z"
        self.put("r", "REGISTER")
        self.put("limit", "LIMIT", effective_at=later, action="debug")
        self.assertIn("limit", self.view["state"]["scheduled"])
        self.assertFalse(self.view["state"]["limits"])
        self.put("s", "START", input="now")
        self.put("t", "RESULT", ref="s", outcome="FAIL", evidence="sample")
        future = self.open().show(as_of=later)["state"]
        self.assertEqual(future["attempts"]["s"]["result"], "t")
        self.assertEqual(future["limits"], {"spec:debug": "limit"})
        with self.assertRaisesRegex(ValueError, "withdraw scheduled"):
            self.put("g", "GOAL", ref="r")
        self.put("w", "WITHDRAW", ref="limit")
        self.put("g", "GOAL", ref="r")
        self.assertFalse(self.log.show(as_of=later)["state"]["limits"])
        self.put("now", "CHOOSE")
        self.put("next", "CHOOSE", effective_at=later)
        self.put("undo", "UNDO", ref="now")
        self.assertEqual(self.log.show(as_of=later)["state"]["choices"], {"spec": "next"})
        self.put("l", "LIMIT", effective_at=later)
        self.put("c", "CLOSE", obj="task", authority="cancel", evidence="done",
                 outcome="CANCELLED", ref="initial")
        self.put("o", "OPEN", obj="task", authority="new")
        self.put("r2", "REGISTER")
        state = self.log.show(as_of=later)["state"]
        self.assertEqual(state["opening"], "o")
        for group in ("limits", "scheduled", "choices"):
            self.assertFalse(state[group])

    def test_revocation_traces_individual_fields_across_goal_revisions(self):
        import task_context
        self.put("rr", "REGISTER", invariants=["old-private"], next_step="old-private",
                 problem="old-private", writes=["public"])
        self.put("l", "LIMIT", "retain restriction", action="publish")
        self.put("rr2", "GOAL", "new title", ref="rr", problem="own problem")
        self.put("rr3", "GOAL", ref="rr2", next_step="new direction")
        self.put("rr4", "GOAL", ref="rr3", stop="keep stop")
        known = self.view["state"]["history"][-1]["at"]
        self.assertEqual(self.view["state"]["history"][-1]["field_sources"]["invariants"], "rr")
        cache = self.log.folder / "index.json"
        old = cache.read_bytes()
        self.put("v", "REVOKE", ref="rr")
        for damaged in (old, b"{"):
            cache.write_bytes(damaged)
            view = self.open().show()
            self.assertIn(view["index"], ("DAMAGED", "OUTDATED"))
            past = self.log.show(known_at=known)
            rebuilt = self.log.update(view["cursor"])
            self.assertEqual(rebuilt["state"], view["state"])
            for result in (view, past, rebuilt):
                self.assertNotIn("old-private", json.dumps(result))
                state = result["state"]
                row = next(e for e in state["history"] if e["id"] == "rr4")
                self.assertEqual(row["field_sources"], dict(problem="rr2", next_step="rr3", stop="rr4"))
                self.assertNotIn("invariants", row)
                self.assertNotIn("writes", row)
                self.assertEqual(row["next_step"], "new direction")
                self.assertEqual(row["problem"], "own problem")
                self.assertEqual(state["limits"], {"spec:publish": "l"})
            self.assertNotIn("old-private", cache.read_text())
        for arm in ("TASK", "MEMORY"):
            answer = task_context.ask(self.registry, dict(request="alpha X7 resume"), arm)
            self.assertNotIn("old-private", json.dumps(answer))
            self.assertIn("new direction", json.dumps(answer))
            self.assertIn("retain restriction", json.dumps(answer))
        self.put("v2", "REVOKE", ref="rr2")
        latest = self.log.show(known_at=known)["state"]["history"][-1]
        self.assertNotIn("problem", latest)
        self.assertEqual(latest["next_step"], "new direction")

    def test_goal_title_can_change_without_lifting_a_publish_limit(self):
        self.put("r", "REGISTER", writes=["preview"], invariants=["same fields"])
        self.put("l", "LIMIT", action="publish")
        self.put("g", "GOAL", "new title", ref="r")
        state = self.open().show()["state"]
        self.assertEqual(state["objects"], {"spec": "g"})
        self.assertEqual(state["limits"], {"spec:publish": "l"})
        self.assertTrue(state["history"][1]["active"])
        self.assertEqual(state["execution"], "NOT_GRANTED")
        for edit in (dict(writes=["new"]), dict(depends_on=["other"]), dict(invariants=[])):
            with self.assertRaisesRegex(ValueError, "withdraw"):
                self.put("bad", "GOAL", ref="g", **edit)
        self.put("s", "START", action="debug", input="title")
        self.put("t", "RESULT", ref="s", outcome="PASS", evidence="observed")
        with self.assertRaisesRegex(ValueError, "restricted"):
            self.put("p", "START", action="publish", input="title")
        self.put("d", "DECIDE", "owner decision")
        with self.assertRaisesRegex(ValueError, "withdraw"):
            self.put("g2", "GOAL", ref="g")
        self.assertFalse(self.view["handoff"]["adoption"])


class Adoption(Fixture):
    def approval(self, **changes):
        row = dict(id="a1", actor="owner", authority="SYNTHETIC_B_APPROVAL", by="sample-owner",
                   scope=dict(project="alpha", change="X7", target="alpha"),
                   purpose="date", track="main", quote="use dates", body="date field",
                   version="v1", reason="stable sorting", supersedes=None)
        return dict(row, **changes)

    def adopt(self, **changes):
        self.view = self.log.adopt(self.view["cursor"], self.approval(**changes))
        return self.view

    def test_adopt_replace_tracks_rebuild_and_recovery(self):
        import documents
        import recovery
        import task_context
        self.put("r", "REGISTER", obj="date", track="demo")
        self.put("c", "CHOOSE", obj="date", track="demo")
        self.put("d", "DECIDE", obj="date", track="demo")
        self.assertEqual(self.view["handoff"]["adoption"], {})
        self.adopt()
        self.adopt(id="p", track="demo", body="number", reason="preview", quote="show number")
        self.adopt(id="q", track="demo", version="v2", body="code", supersedes="p",
                   quote="change preview", reason="shorter")
        answer = task_context.ask(self.registry, dict(request="alpha X7 resume [demo/date]"))
        self.assertEqual(answer["adoption"]["heads"], ["q"])
        docs = documents.query(self.registry, "alpha", "X7")["purposes"]
        self.assertEqual(docs["date"]["current"], "v1")
        self.assertEqual(docs["demo.date"]["current"], "v2")
        self.assertEqual(docs["demo.date"]["selected"]["text"], "code")
        self.assertEqual(self.view["handoff"]["adoption"]["date"]["heads"], ["a1"])
        (self.log.folder / "index.json").unlink()
        self.assertEqual(self.open().show()["handoff"]["adoption"], self.view["handoff"]["adoption"])
        self.assertEqual(recovery.rehearse(self.registry, "alpha", "X7")["reproduction"], "MATCH")

    def test_missing_or_wrong_approval_and_concurrent_update(self):
        for changed in (dict(quote=" "), dict(reason=""), dict(actor="worker"),
                        dict(authority="DECIDE"), dict(scope=self.log.binding),
                        dict(supersedes="not-the-head")):
            with self.assertRaises(ValueError):
                self.adopt(**changed)
        self.assertFalse((self.root / "alpha/documents").exists())
        cursor = self.view["cursor"]
        def submit(key):
            try:
                return self.open().adopt(cursor, self.approval(id=key))["write"]
            except ValueError as exc:
                self.assertIn("reopen", str(exc))
                return "CONFLICT"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(submit, ["a", "b"]), ["ADOPTED", "CONFLICT"])
        self.view = self.log.show()
        with self.assertRaisesRegex(ValueError, "replacement"):
            self.adopt(id="n", version="v2")

    def test_interruption_lost_reply_missing_or_truncated_manifest(self):
        import documents
        original = journal.replace
        def fail(folder, name, value):
            if name == "b-required.json":
                raise InterruptedError
            original(folder, name, value)
        with patch.object(journal, "replace", fail), self.assertRaises(InterruptedError):
            self.adopt()
        query = documents.query(self.registry, "alpha", "X7")
        self.assertTrue(query["unregistered"])
        self.assertEqual(query["purposes"], {})
        self.adopt()
        manifest = self.root / "alpha/checks/X7/b-required.json"
        before = manifest.read_bytes()
        def lose_reply(folder, name, value):
            original(folder, name, value)
            if name == "b-prefix.json":
                raise InterruptedError
        change = dict(id="a2", version="v2", supersedes="a1")
        with patch.object(journal, "replace", lose_reply), self.assertRaises(InterruptedError):
            self.adopt(**change)
        self.assertEqual(self.adopt(**change)["write"], "ALREADY_ADOPTED")
        current = self.view["handoff"]["adoption"]["date"]
        path = self.root / "alpha/documents/X7" / current["original"]["path"]
        path.unlink()
        self.assertIsNone(self.log.show()["handoff"]["adoption"]["date"]["version"])
        with self.assertRaises(ValueError):
            self.adopt(id="a3", version="v3", supersedes="a2")
        manifest.write_bytes(before)
        with self.assertRaisesRegex(ValueError, "replaced"):
            self.log.show()
        manifest.unlink()
        with self.assertRaisesRegex(ValueError, "missing required"):
            self.log.show()

    def test_formal_decision_effective_time_and_knowledge(self):
        self.adopt(effective_at="2020-01-01T00:00:00Z")
        known = self.view["handoff"]["discussions"][-1]["at"]
        self.adopt(id="a2", version="v2", supersedes="a1", effective_at="2020-02-01T00:00:00Z")
        self.adopt(id="a3", version="v3", supersedes="a2", effective_at="2090-03-01T00:00:00Z")
        def as_at(when, **kwargs):
            return self.log.show(as_of=when, **kwargs)["documents"]["purposes"]["date"]["current"]
        self.assertEqual(as_at("2020-02-02T00:00:00Z", known_at=known), "v1")
        self.assertEqual(as_at("2020-02-02T00:00:00Z"), "v2")
        self.assertEqual(self.log.show()["handoff"]["adoption"]["date"]["version"], "v2")
        self.assertEqual(as_at("2090-03-02T00:00:00Z"), "v3")

    def test_scheduled_replacement_reserves_only_its_chain(self):
        self.adopt(id="K9")
        self.adopt(id="K11", version="v2", supersedes="K9", effective_at="2090-01-01T00:00:00Z",
                   until="2090-02-01T00:00:00Z")
        def files():
            return {str(p): p.read_bytes() for name in ("documents", "checks")
                    for p in (self.root / "alpha" / name).rglob("*") if p.is_file()}
        before = files()
        for prior, start in (("K9", None), ("K9", "2090-03-01T00:00:00Z"),
                             ("K11", "2090-01-01T00:00:00Z"), ("K11", "2090-01-31T23:59:59Z")):
            self.view = self.open().show()
            with self.assertRaisesRegex(ValueError, "replacement"):
                self.adopt(id="K12", version="v3", supersedes=prior,
                           **({"effective_at": start} if start else {}))
            self.assertEqual(files(), before)
        self.adopt(id="d", track="demo")
        self.adopt(id="u", purpose="sort", effective_at="2090-01-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "replacement"):
            self.adopt(id="u2", purpose="sort", version="v2")
        self.adopt(id="K12", version="v3", supersedes="K11",
                   effective_at="2090-02-01T01:00:00+01:00", until="2090-03-01T00:00:00Z")
        self.assertEqual(self.view["handoff"]["adoption"]["date"]["heads"], ["K9"])
        for month, expected in (("01", "v2"), ("02", "v3"), ("03", None)):
            docs = self.open().show(as_of=f"2090-{month}-01T00:00:00Z")["documents"]["purposes"]
            self.assertEqual(docs["date"]["current"], expected)
            self.assertEqual(docs["demo.date"]["current"], "v1")
            self.assertEqual(docs["sort"]["current"], "v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
