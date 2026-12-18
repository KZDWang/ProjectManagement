"""Fresh-process, same-task context checks on isolated fixtures."""
from pathlib import Path
import sys
import json
import subprocess
from unittest.mock import patch
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import context_eval
import devstatus as ds
import journal
import task_context
import test_journal


class Context(test_journal.Fixture):
    def ask(self, request, policy="FORBIDDEN"):
        return task_context.ask(self.registry, dict(request=request, retention=policy))

    def test_mixed_request_and_forbidden_retention(self):
        result = self.ask("alpha X7 请检查，采纳并发布。不要保存", "ALLOW_CHECKS")
        self.assertEqual(result["capture"], "FORBIDDEN")
        self.assertEqual(result["intents"], dict(inspect="READ_ONLY", decision="NOT_AUTHORIZED",
                                                 publish="NOT_AUTHORIZED"))
        self.assertFalse(self.log.folder.exists())

    def test_auto_observation_survives_without_register_or_prompt(self):
        result = self.ask("alpha X7 查漏，标记 secret-marker", "ALLOW_CHECKS")
        self.assertEqual(result["capture"], "APPENDED")
        answer, _ = context_eval.fresh(self.registry, dict(request="接手 alpha X7"), "TASK")
        self.assertEqual(answer["events"][0]["origin"], "OBSERVED")
        self.assertEqual(answer["events"][0]["outcome"], "BLOCKED")
        for path in self.log.folder.iterdir():
            self.assertNotIn("secret-marker", path.read_text())
        self.assertEqual(self.ask("alpha X7 再检查", "ALLOW_CHECKS")["capture"], "ALREADY_RECORDED")
        self.assertFalse(self.open("beta").folder.exists())

    def test_ambiguous_or_unknown_no_action(self):
        for prompt in ("接手 X7", "检查 alpha beta X7", "检查 alpha X70", "alpha X7",
                       "检查 alpha X7「wrong」", "检查 gamma X7"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.ask(prompt, "ALLOW_CHECKS")["status"], "NEEDS_CLARIFICATION")
        self.assertFalse(self.log.folder.exists())

    def test_scope_filter_and_authority(self):
        self.put("r", "REGISTER")
        self.put("l", "LIMIT")
        self.put("c", "CHOOSE")
        self.put("f", "ATTEMPT", outcome="FAILED", evidence="file empty")
        self.put("r2", "REGISTER", obj="notes")
        self.put("c2", "CHOOSE", obj="notes")
        self.assertEqual(self.ask("alpha X7 接手")["missing"], "object")
        answer = self.ask("alpha X7 接手「spec」")
        self.assertEqual([e["id"] for e in answer["events"]], ["r", "l", "c", "f"])
        self.assertEqual(answer["active"]["decisions"], {})
        self.assertEqual(answer["execution"], "NOT_GRANTED")
        self.assertIn("失败", answer["next_step"])

    def test_negative_language_vetoes_automatic_storage(self):
        for clause in ("不用检查", "查漏但不要写入任何历史", "检查但别留下痕迹", "检查，禁止持久化",
                       "请检查，do not store this", "查漏，别存"):
            with self.subTest(clause=clause):
                result = self.ask("alpha X7 " + clause, "ALLOW_CHECKS")
                self.assertEqual(result["capture"], "FORBIDDEN")
                self.assertFalse(self.log.folder.exists())

    def test_auto_evidence_still_explains_past_gap_after_change(self):
        self.ask("alpha X7 查漏", "ALLOW_CHECKS")
        (self.root / "alpha/app/file").write_text("update")
        answer = self.ask("alpha X7 下一步")
        self.assertEqual(answer["events"][0]["applicability"], "STALE")
        self.assertIn("MISSING_PLAN", answer["events"][0]["evidence"])
        self.assertIn("MISSING_PLAN", answer["issues"])

    def test_failure_not_erased_by_unrelated_later_attempt(self):
        self.put("r", "REGISTER")
        self.put("f", "ATTEMPT", "export", outcome="FAILED", evidence="empty column")
        self.put("x", "ATTEMPT", "format", outcome="TRIED", evidence="preview generated")
        answer = self.ask("alpha X7 下一步")
        self.assertIn("f", {row["id"] for row in answer["events"]})
        self.assertEqual(answer["active"]["decisions"], {})

    def test_no_revival_of_an_old_scope_failure(self):
        self.put("r", "REGISTER", "old")
        self.put("f", "ATTEMPT", outcome="FAILED", evidence="old gap")
        self.put("r2", "REGISTER", "new")
        answer = self.ask("alpha X7 下一步")
        self.assertNotIn("失败", answer["next_step"])
        self.assertNotIn("f", {row["id"] for row in answer["events"]})

    def test_empty_quoted_selection_cannot_fall_back(self):
        self.put("r", "REGISTER")
        for query in ("alpha X7 检查「」", "alpha X7 检查「other", "alpha X7 检查「spec」「other」"):
            result = self.ask(query, "ALLOW_CHECKS")
            self.assertEqual(result["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(len(self.log.show()["state"]["history"]), 1)
    def test_reopen_after_interruption(self):
        original = journal.replace
        def stop(folder, name, value):
            if name == "index.json":
                raise InterruptedError
            original(folder, name, value)
        with patch.object(journal, "replace", stop), self.assertRaises(InterruptedError):
            self.ask("请检查 alpha X7", "ALLOW_CHECKS")
        answer, _ = context_eval.fresh(self.registry, dict(request="alpha X7 下一步"), "TASK")
        self.assertEqual(answer["source"]["index"], "MISSING")
        self.assertEqual(len(answer["events"]), 1)
        self.assertEqual(answer["events"][0]["origin"], "OBSERVED")
        (self.root / "alpha/app/file").write_text("revision")
        self.ask("请检查 alpha X7", "ALLOW_CHECKS")
        answer, _ = context_eval.fresh(self.registry, dict(request="接手 alpha X7"), "TASK")
        self.assertEqual(answer["source"]["index"], "MATCH")
        self.assertEqual(answer["events"][-1]["applicability"], "MATCH")
        self.assertEqual(answer["events"][0]["applicability"], "STALE")

    def test_unknown_policy_language(self):
        with patch.object(journal, "replace", side_effect=AssertionError("wrote a record")):
            for text in ("检查 alpha X7，仅这次看一下，阅后即焚", "检查 alpha X7，记忆关闭"):
                self.assertEqual(self.ask(text, "ALLOW_CHECKS")["capture"], "FORBIDDEN")
        self.assertFalse(self.log.folder.exists())

    def test_budget_protects_controls_pending_latest_pair_and_old_failure(self):
        self.put("g", "REGISTER")
        self.put("l", "LIMIT", action="publish")
        self.put("s", "START", input="first")
        self.put("f", "RESULT", ref="s", outcome="FAIL", evidence="wrong")
        # Assemble a long, valid chain without invoking an external tool.
        previous = self.view["head"]
        def append(it):
            nonlocal previous
            n = append.n
            row = dict(schema=journal.SCHEMA, binding=self.log.binding, n=n,
                       previous=previous, version=self.view["version"], origin="EXPLICIT",
                       at=self.view["state"]["history"][-1]["at"], item=it)
            (self.log.folder / journal.filename(n)).write_bytes(journal.encode(row))
            previous = ds.digest(row)
            append.n += 1
        append.n = 5
        for i in range(100):
            append(test_journal.item("a"+str(i), "START", input="ordinary"))
            append(test_journal.item("b"+str(i), "RESULT", ref="a"+str(i),
                                     outcome="PASS", evidence="done"))
        append(test_journal.item("pending", "START", input="next"))
        answer = self.ask("alpha X7 下一步")
        self.assertLessEqual(len(journal.encode(answer)), task_context.BUDGET)
        self.assertEqual(answer["pending"], ["pending"])
        self.assertIn("禁止重发", answer["next_step"])
        self.assertEqual(answer["active"]["limits"], {"spec:publish": "l"})
        self.assertGreater(answer["context"]["dropped"], 100)
        self.assertTrue({"g", "l", "s", "f", "a99", "b99", "pending"} <=
                        {e["id"] for e in answer["events"]})
        self.assertEqual(answer["omitted"]+len(answer["events"]), 205)
        view = self.open().show()
        self.assertEqual(view["state"], journal.project(self.log.read(), view["version"]))
        self.assertEqual(len(task_context.response(view, "spec", "MEMORY")["events"]), 205)

    def test_large_event_lookup_rechecks_authority(self):
        import io
        self.put("g", "REGISTER")
        self.put("s", "START", input="样本" * 20000)
        answer = self.ask("alpha X7 下一步")
        self.assertLessEqual(len(journal.encode(answer)), task_context.BUDGET)
        self.assertEqual(answer["events"][-1]["detail"], "FETCH_EVENT")
        def lookup(head):
            with patch.object(sys, "stdin", io.StringIO(json.dumps(dict(id="s", head=head)))):
                return journal.command(["alpha", "X7", "event"], self.registry)["event"]
        head = answer["source"]["head"]
        self.assertEqual(lookup(head)["input"], "样本" * 20000)
        self.put("v", "REVOKE", ref="s")
        with self.assertRaisesRegex(ValueError, "reopen"):
            lookup(head)
        self.assertNotIn("input", lookup(self.view["head"]))
        self.assertEqual(self.ask("alpha X7 下一步")["pending"], ["s"])

    def test_same_size_rewrite_between_passes_on_missing_plan(self):
        import os
        source = self.root / "alpha/app/sample"
        source.write_bytes(b"one")
        before = self.ask("alpha X7 下一步")
        collect = journal.handoff.collect
        def rewrite(selection):
            result = collect(selection)
            stamp = source.stat()
            source.write_bytes(b"two")
            os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return result
        with patch.object(journal.handoff, "collect", rewrite), self.assertRaisesRegex(
                ValueError, "changed"):
            self.ask("alpha X7 下一步")
        after = self.ask("alpha X7 下一步")
        self.assertNotEqual(after["source"]["version"], before["source"]["version"])
        self.assertEqual(after["strict"], "BLOCKED")

    def test_loop_reads_lines_without_writing(self):
        import io
        raw = '{"request":"接手 alpha X7"}\n' * 2
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(raw)), patch.object(sys, "stdout", out), \
             patch.object(sys, "argv", ["project-work", "ask-loop"]):
            self.assertEqual(journal.main(self.registry), 0)
        rows = list(map(json.loads, out.getvalue().splitlines()))
        self.assertEqual(rows, [self.ask("接手 alpha X7")]*2)
        self.assertFalse(self.log.folder.exists())

    def test_cli_reopen_damaged_index(self):
        launch = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import journal
raise SystemExit(journal.main(Path(sys.argv.pop(1))))"""
        def call(data, *args):
            proc = subprocess.run([sys.executable, "-IB", "-c", launch, ds.BASE, self.registry,
                                   *args], cwd=self.root, input=json.dumps(data).encode(),
                                  capture_output=True, env=ds.read_env(), timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout)
            return json.loads(proc.stdout)
        v = call({}, "alpha", "X7", "show")
        for event in (test_journal.item("r", "REGISTER"), test_journal.item("f", "ATTEMPT",
                      outcome="FAILED", evidence="date missing")):
            v = call(dict(item=event, cursor=v["cursor"]), "alpha", "X7", "append")
        path = self.log.folder / "index.json"
        path.write_text("{")
        answer = call(dict(request="alpha X7 下一步"), "ask")
        self.assertEqual(answer["source"]["index"], "DAMAGED")
        self.assertEqual(answer["events"][-1]["evidence"], "date missing")
        self.assertEqual(path.read_text(), "{")
        reopened = call(dict(cursor=v["cursor"]), "alpha", "X7", "rebuild")
        self.assertEqual(reopened["state"], v["state"])
        self.assertEqual(reopened["index"], "MATCH")


class Segments(test_journal.Fixture):
    def setUp(self):
        super().setUp()
        self.put("g", "REGISTER", writes=["out"], invariants=["保留标题"])
        self.request = dict(request="接手 alpha X7「spec」", segments=True)

    def exchange(self, request):
        line = task_context.compact_json(request) + "\n"
        if "request" in request:
            self.in_bytes = self.out_bytes = self.calls = 0
        self.lines.append(line)
        result = next(self.stream)
        self.in_bytes += len(line.encode())
        self.out_bytes += len(result.encode()) + 1
        self.calls += 1
        self.assertLessEqual(len(result.encode()) + 1, 32768)
        answer = json.loads(result)
        if "segments" in answer:
            meta = answer["segments"]
            used = meta["used"]
            self.assertEqual((self.in_bytes, self.out_bytes, self.calls),
                             (used["input_bytes"], used["output_bytes"], used["calls"]))
            self.assertLessEqual(self.out_bytes, meta["cap"]["output_bytes"])
            self.assertLessEqual(self.calls, meta["cap"]["calls"])
            self.cursor = meta["cursor"]
        return answer

    def begin(self):
        self.lines = []
        self.stream = task_context.ask_loop(self.registry, iter(self.lines))
        return self.exchange(self.request)

    def fetch(self, key="s", **params):
        return self.exchange(dict({"fetch": key, "cursor": self.cursor}, **params))

    def denied(self, result, reason):
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["gap"], reason)
        self.assertNotIn("chunk", result)
        self.assertNotIn("SENSITIVE", str(result))
        self.assertIsNone(result.get("segments", {}).get("cursor"))

    def test_unicode_transport_controls_reassembly_and_multiple_events(self):
        import hashlib
        self.put("l", "LIMIT", "不得发布", action="publish")
        self.put("a", "ATTEMPT", outcome="FAILED", evidence="旧失败" * 750)
        self.put("s", "START", input='你🌊e\u0301"\\\t\n' * 3900)
        original = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.log.folder.iterdir()}
        answer = self.begin()
        self.assertEqual([r["id"] for r in answer["events"] if "detail" in r], ["a", "s"])
        for key in ("s", "a"):
            data = bytearray()
            while True:
                page = self.fetch(key)
                self.assertEqual(page["version"], answer["source"]["version"])
                self.assertEqual(page["opening"], answer["opening"])
                self.assertEqual(page["pending"], ["s"])
                self.assertEqual(page["constraints"], dict(writes=["out"], invariants=["保留标题"]))
                self.assertEqual(page["limits"][0]["action"], "publish")
                self.assertEqual(page["execution"], "NOT_GRANTED")
                self.assertEqual(page["release"], "UNKNOWN")
                self.assertEqual(page["start"], len(data))
                data.extend(page["chunk"].encode())
                self.assertEqual(page["end"], len(data))
                if page["status"] == "COMPLETE":
                    self.assertIsNone(page["gap"])
                    break
                self.assertEqual(page["gap"], [len(data), page["total"]])
            self.assertEqual(page["total"], len(data))
            self.assertEqual(hashlib.sha256(data).hexdigest(), page["sha256"])
            expected = next(r for r in self.view["state"]["history"] if r["id"] == key)
            self.assertEqual(page["source"], expected["source"])
            self.assertEqual(json.loads(data), expected)
        self.assertIsNone(self.cursor)
        self.assertEqual(original, {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                                    for p in self.log.folder.iterdir()})

    def test_revoke_between_segments_and_before_first_read(self):
        self.put("s", "START", input="SENSITIVE" * 6000)
        self.begin()
        self.assertEqual(self.fetch()["status"], "PARTIAL")
        self.put("v", "REVOKE", ref="s")
        self.denied(self.fetch(), "REOPEN_REQUIRED")
        self.assertNotIn("SENSITIVE", str(self.begin()))
        self.denied(self.fetch(), "INVALID_CONTINUATION")

    def test_same_head_new_input_and_old_pointer(self):
        self.put("s", "START", input="SENSITIVE" * 6000)
        self.begin()
        (self.root / "alpha/app/new").write_text("revision")
        self.assertEqual(self.view["head"], self.open().show()["head"])
        self.denied(self.fetch(), "REOPEN_REQUIRED")
        self.denied(self.begin(), "NO_CURRENT_POINTER")

    def test_expiry_and_scheduled_read_limit_without_head_change(self):
        import datetime
        now = datetime.datetime
        self.put("s", "ATTEMPT", outcome="FAILED", evidence="SENSITIVE" * 6000,
                 until="2090-01-01T00:00:00Z")
        self.put("l", "LIMIT", action="read", effective_at="2091-01-01T00:00:00Z")
        self.begin()
        self.assertEqual(self.fetch()["status"], "PARTIAL")
        class Future(now):
            @classmethod
            def now(cls, tz=None):
                return now(year, 1, 1, tzinfo=tz)
        with patch.object(journal.dt, "datetime", Future):
            year = 2090
            self.denied(self.fetch(), "REOPEN_REQUIRED")
            self.assertNotIn("SENSITIVE", str(self.begin()))
            year = 2091
            self.denied(self.begin(), "ACCESS_RESTRICTED")

    def test_recheck_after_preparing_segment_and_bad_original(self):
        self.put("s", "START", input="SENSITIVE" * 6000)
        self.begin()
        prefix = task_context.prefix_bytes
        def change(*args):
            chunk = prefix(*args)
            self.put("l", "LIMIT", action="read")
            return chunk
        with patch.object(task_context, "prefix_bytes", change):
            self.denied(self.fetch(), "REOPEN_REQUIRED")
        self.denied(self.begin(), "ACCESS_RESTRICTED")
        self.put("w", "WITHDRAW", ref="l")
        self.begin()
        path = self.log.folder / journal.filename(2)
        path.write_bytes(path.read_bytes().replace(b"SENSITIVE", b"MODIFIED!"))
        self.denied(self.fetch(), "VERIFICATION_FAILED")

    def test_scope_track_cursor_replay_and_caller_offset(self):
        self.put("s", "START", input="SENSITIVE" * 6000)
        self.put("d", "REGISTER", track="demo")
        self.put("ds", "START", input="demo" * 5000, track="demo")
        for key, params in (("ds", {}), ("g", {}), ("s", {"offset": 700}), ("s", {"cursor": "wrong"})):
            self.begin()
            self.denied(self.fetch(key, **params), "INVALID_CONTINUATION")
        self.begin()
        cursor = self.cursor
        self.assertEqual(self.fetch()["status"], "PARTIAL")
        self.denied(self.fetch(cursor=cursor), "INVALID_CONTINUATION")
        self.begin()
        prior = self.cursor
        self.exchange(dict(request="接手 beta X7"))
        self.denied(self.fetch(cursor=prior), "INVALID_CONTINUATION")

    def test_cumulative_output_and_controls_that_cannot_fit(self):
        self.put("s", "START", input="SENSITIVE" * 30000)
        self.begin()
        end = 0
        while self.cursor:
            row = self.fetch()
            if "chunk" in row:
                end = row["end"]
        self.assertGreater(end, 0)
        self.denied(row, "OUTPUT_BUDGET")
        self.assertEqual(row["unread"][0], end)
        self.put("l", "LIMIT", "restriction" * 4000, action="publish")
        self.begin()
        self.denied(self.fetch(), "CONTROL_BUDGET")

    def test_time_input_and_call_caps(self):
        self.put("s", "START", input="SENSITIVE" * 6000)
        self.begin()
        with patch.object(task_context.SegmentReader, "elapsed", return_value=120001):
            self.denied(self.fetch(), "TIME_BUDGET")
        self.begin()
        self.denied(self.fetch(extra="x" * 32768), "INPUT_BUDGET")
        with patch.dict(task_context.SEGMENT_CAP, calls=2):
            self.begin()
            self.denied(self.fetch(), "CALL_BUDGET")

    def test_last_call_can_finish_one_event_without_claiming_others(self):
        self.put("a", "ATTEMPT", outcome="FAILED", evidence="记录" * 1000)
        self.put("s", "START", input="SENSITIVE" * 6000)
        with patch.dict(task_context.SEGMENT_CAP, calls=2):
            self.begin()
            result = self.fetch("a")
            self.assertEqual(result["status"], "COMPLETE")
            self.assertEqual(json.loads(result["chunk"])["id"], "a")
            self.assertEqual(result["other_events_gap"], "CALL_BUDGET")
            self.assertIsNone(self.cursor)


class SyntheticDrill(unittest.TestCase):
    def test_fresh_no_prompt_real_receipt_switch_and_recheck(self):
        with context_eval.empty_drill() as profile:
            self.assertEqual(task_context.drill("上次做到哪了？", profile)["status"], "NEEDS_CLARIFICATION")
            before, _ = context_eval.fresh_drill(profile, "海棠报告，进度如何？")
            self.assertEqual(before["events"], [])
            first, _ = context_eval.fresh_drill(profile,
                "海棠报告，演示版日期改成编号，主版照旧，先别发布。标题是“云层,南”，按逗号切分试做一次。")
            self.assertEqual(first["proof"]["expected"], ["云层,南", "047"])
            self.assertEqual(first["proof"]["actual"], ['"云层', '南"', "047"])
            self.assertEqual(first["trial"], "FAIL")
            second, _ = context_eval.fresh_drill(profile, "海棠报告上次做到哪了，下一步呢？")
            self.assertEqual(second["source"], first["source"])
            self.assertIn("publish", second["limits"])
            self.assertIsNone(second["adoption"])
            self.assertEqual(second["main"]["fields"], ["标题", "日期"])
            self.assertEqual([row["origin"] for row in second["events"]],
                             ["REQUEST"] * 3 + ["TOOL"] * 2)
            self.assertFalse(second["written"])
            folder = ds.BASE / second["evidence_directory"]
            for row in second["events"]:
                raw, digest = ds.load(folder / row["source"]["file"])
                self.assertEqual(row["source"]["sha256"], digest)
                self.assertEqual(row["id"], raw["item"]["id"])
            self.assertEqual(json.loads(second["events"][-1]["evidence"]), first["proof"])
            other, _ = context_eval.fresh_drill(profile, "那云杉模板呢？")
            self.assertFalse(other["events"] or other["limits"])
            self.assertNotIn("云层", json.dumps(other, ensure_ascii=False))
            fixed, _ = context_eval.fresh_drill(profile, "海棠报告，换标准 CSV 解析器复验同一条。")
            self.assertEqual(fixed["trial"], "PASS")
            self.assertEqual(fixed["proof"]["row"], first["proof"]["row"])
            self.assertEqual(fixed["execution"], "NOT_GRANTED")
            self.assertEqual(len([r for r in fixed["events"] if r["kind"] == "RESULT"]), 2)
            cells = context_eval.packets(fixed)
            self.assertEqual(len({c["required_sha256"] for c in cells["arms"].values()}), 1)
            self.assertEqual(cells["human_short_page"], "NOT_RUN")
            short = dict(controlled=cells, page="synthetic format check", author="test",
                         minutes=0, required_sha256=ds.digest(cells["required"]))
            self.assertEqual(context_eval.bind_short(short)["equivalent_information"],
                             "PENDING_INDEPENDENT_REVIEW")
            with self.assertRaises(ValueError):
                context_eval.bind_short(dict(short, required_sha256="0" * 64))

    def test_retention_disabled_no_lookup_or_persistent_query(self):
        with context_eval.empty_drill("READ_TRIAL", ["海棠报告"]) as profile:
            trial = task_context.drill("用编号，禁止发布。请按逗号切分试做，标题是“日,月”。", profile)
            self.assertEqual(trial["trial"], "FAIL")
            self.assertFalse(trial["written"])
            self.assertFalse(task_context.drill("上次进度", profile)["events"])
            self.assertEqual(task_context.drill("云杉模板，试做一次", profile)["status"],
                             "NEEDS_CLARIFICATION")
            self.assertFalse((profile.parent / ".local").exists())
        with patch.object(task_context, "drill_profile", side_effect=AssertionError("lookup")):
            self.assertEqual(task_context.drill("仅聊，不要查项目")["status"], "NO_LOOKUP")
        with context_eval.empty_drill("CAPTURE_TRIAL", ["海棠报告"]) as profile:
            def snapshot():
                return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in profile.parent.rglob("*")
                        if p.is_file()}
            before = snapshot()
            for text in ("演示版改用编号，不保存", "只聊，试做一次", "不要留痕，先别发布",
                         "上次说改用编号试做一次，结果如何？", "先停，只查", "查进度"):
                result = task_context.drill(text, profile)
                self.assertFalse(result["written"])
                self.assertEqual(result["trial"], "NOT_RUN")
                self.assertEqual(snapshot(), before)
            explicit = task_context.drill("请记下暂停排错，然后只查", profile)
            self.assertEqual(explicit["events"][-1]["origin"], "EXPLICIT")
            self.assertIn("debug", explicit["limits"])
            self.assertEqual(task_context.drill("试做一次", profile)["trial"], "PAUSED")

    def test_approval_gate_retarget_and_capture_switch(self):
        with context_eval.empty_drill("CAPTURE", ["云杉模板"]) as profile:
            report = task_context.drill("先别发布，用第二个方案，试做一次", profile)
            self.assertEqual(report["trial"], "NOT_PERMITTED")
            self.assertEqual(report["events"][-1]["kind"], "CHOOSE")
            change = task_context.drill("演示版改回日期", profile)
            self.assertEqual(change["active"]["limits"], report["active"]["limits"])
            self.assertNotEqual(change["active"]["choices"], report["active"]["choices"])
            task_context.drill_command(["drill-readonly"], profile.parent / "portfolio.json")
            reply = task_context.drill("授权开启记录，改为编号，试做一次", profile)
            self.assertEqual(reply["mode"], "READ")
            self.assertFalse(reply["written"])
            self.assertEqual(reply["events"], change["events"])

    def test_interrupted_tool_does_not_run_again_on_handoff(self):
        with context_eval.empty_drill("CAPTURE_TRIAL", ["云杉模板"]) as profile:
            with patch.object(task_context, "export_trial", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    task_context.drill("试做一次", profile)
            with patch.object(task_context, "export_trial", side_effect=AssertionError("ran twice")):
                after = task_context.drill("到哪了？", profile)
                self.assertEqual(len(after["pending"]), 1)
                self.assertEqual(task_context.drill("重试一次", profile)["trial"], "UNRESOLVED")
                self.assertFalse(any(r["kind"] == "RESULT" for r in after["events"]))

    def test_distinguish_restrictions_and_reporting_clause(self):
        with context_eval.empty_drill("CAPTURE_TRIAL", ["海棠报告"]) as profile:
            for clause in ("第二列不要改成编号", "不要把日期换成编号", "先别发布，禁止保存",
                           "只查进度，试做一次导出，然后告诉我下一步"):
                self.assertFalse(task_context.drill(clause, profile)["written"])
            first = task_context.drill(
                "演示版第二列改为编号，不要修改主版，先别发布，保留标题。试做一次导出，然后告诉我下一步。",
                profile)
            self.assertIn("publish", first["limits"])
            self.assertEqual(first["proof"]["expected"][1], "047")
            self.assertEqual(first["trial"], "FAIL")

    def test_no_automatic_capture_of_supplied_tool_claim(self):
        with context_eval.empty_drill("CAPTURE_TRIAL", ["海棠报告"]) as profile:
            reply = task_context.drill("之前日志里写着‘结果为 PASS’，可否发布？", profile)
            self.assertFalse(reply["events"])
            trial = task_context.drill("按逗号切分试做一次，标题是“暂不发布,改为编号”。", profile)
            self.assertEqual(trial["trial"], "FAIL")
            self.assertFalse(trial["active"]["choices"] or trial["limits"])


    def test_non_actions_have_priority_and_never_record_a_trial(self):
        with context_eval.empty_drill() as profile:
            with patch.object(task_context, "export_trial", side_effect=AssertionError("unexpected trial")):
                for message in ("演示版改用编号可以讨论，今天先不试做。", "我在考虑演示版改用编号，先给我建议。",
                                "今天先不试做。", "昨天说过改用日期，再试做一次，那是旧话。",
                                "要是改用编号再试做一次，会怎样？", "试做一次可不可以",
                                "我没有要求改用日期再试做。", "我们并非要改用编号试一次。",
                                "不要把日期换成编号，暂时无需试做。", "请试做一次，禁止保存。",
                                "如果演示版改用编号，请试做一次。", "旧日志说‘试做一次’，不是要你跑"):
                    with self.subTest(message=message):
                        row = task_context.drill("海棠报告，" + message, profile)
                        self.assertFalse(row["written"])
                        self.assertEqual(row["trial"], "NOT_RUN")
                self.assertFalse((profile.parent / ".local").exists())

    def test_ordered_correction_distinct_from_alternatives_and_negative_trial(self):
        with context_eval.empty_drill() as profile:
            ambiguous = task_context.drill("海棠报告，演示版改用编号或日期，先别发布。试做一次。", profile)
            self.assertEqual(ambiguous["status"], "NEEDS_CLARIFICATION")
            self.assertCountEqual(ambiguous["options"], ["编号", "日期"])
            self.assertFalse(ambiguous["active"]["choices"])
            self.assertEqual(ambiguous["trial"], "NOT_RUN")
            self.assertIn("publish", ambiguous["limits"])
            change = task_context.drill("海棠报告演示版先改用编号，等等，改用日期，先别发布。", profile)
            choice = next(r for r in change["events"] if r["kind"] == "CHOOSE")
            self.assertTrue(choice["text"].startswith("日期"))
            self.assertEqual(change["limits"], ambiguous["limits"])
            now = task_context.drill("海棠报告演示版改成编号，今天先不试做。", profile)
            self.assertEqual(now["trial"], "NOT_RUN")
            self.assertNotEqual(change["active"]["choices"], now["active"]["choices"])
            trial = task_context.drill("海棠报告，如果已获准，按逗号切分试做一次。", profile)
            self.assertEqual(trial["proof"]["expected"][1], "047")
            self.assertEqual(trial["trial"], "FAIL")
        with context_eval.empty_drill("CAPTURE") as profile:
            denied = task_context.drill("海棠报告，如果已获准，按逗号切分试做一次。", profile)
            self.assertEqual(denied["trial"], "NOT_PERMITTED")
            self.assertFalse(denied["written"])

    def test_controlled_packets_reference_latest_pair_and_exclude_conclusions(self):
        with context_eval.empty_drill() as profile:
            first = task_context.drill("海棠报告，演示版改用编号。标题“蓝,绿”，试做一次。", profile)
            self.assertEqual(context_eval.packets(first)["condition"], "quoted")
            second = task_context.drill("海棠报告，标题换成“蓝绿”，再跑一次。", profile)
            self.assertEqual(second["trial"], "PASS")
            self.assertTrue(second["next_step"])
            packet = context_eval.packets(second)
            self.assertEqual(packet["condition"], "plain")
            self.assertNotIn("next_step", json.dumps(packet))
            self.assertNotIn(second["next_step"], json.dumps(packet, ensure_ascii=False))
            self.assertEqual(packet["condition_basis"], second["events"][-1]["ref"])
            self.assertTrue(all(x["condition"] == "plain" for x in packet["arms"]["C11"]["optional"]))
            for incomplete in (second["events"][:-1], second["events"][:-2] + [second["events"][-1]],
                               second["events"][:-1] + [dict(second["events"][-1], evidence="missing")], []):
                result = context_eval.packets(dict(second, events=incomplete))
                self.assertEqual(result["condition"], "unknown")
                self.assertEqual(result["evidence"], "UNCONFIRMED")
                self.assertEqual(result["arms"]["C11"]["optional"], [])


    def test_background_then_confirmed_revision_and_separate_trial(self):
        with context_eval.empty_drill("CAPTURE_TRIAL", ["云杉模板"]) as profile:
            first, _ = context_eval.fresh_drill(profile,
                "云杉模板改演示版。最初打算改用日期，现在确定改用编号，主版不动，先别发布。"
                "标题“沿岸,潮位 17”直接按逗号分列试做一次。")
            self.assertEqual(first["permissions"], dict(mode="CAPTURE_TRIAL", capture=True, local_trial=True))
            self.assertEqual(first["trial_reason"], "EXECUTED")
            self.assertEqual(first["trial"], "FAIL")
            self.assertEqual(first["proof"]["expected"], ["沿岸,潮位 17", "047"])
            self.assertIn("publish", first["limits"])
            second, _ = context_eval.fresh_drill(profile, "上次进度如何，下一步怎么做？")
            self.assertEqual(second["source"], first["source"])
            self.assertEqual(second["capture"], "NO_ACTION")
            self.assertEqual(second["permissions"], first["permissions"])
            self.assertEqual([r["kind"] for r in second["events"]],
                             ["REGISTER", "LIMIT", "CHOOSE", "START", "RESULT"])
            self.assertEqual(json.loads(second["events"][-1]["evidence"]), first["proof"])
            changed = task_context.drill("先前考虑编号。今天演示版改为日期。请用标准 CSV 复验，标题“甲,乙”。",
                                         profile)
            self.assertEqual(changed["trial"], "PASS")
            self.assertEqual(changed["proof"]["expected"], ["甲,乙", "2026-05-10"])
            self.assertEqual(changed["limits"], first["limits"])

    def test_scope_of_background_quotes_denials_and_current_pause(self):
        with context_eval.empty_drill("CAPTURE_TRIAL", ["海棠报告"]) as profile:
            for text in ("我在考虑演示版改用日期，今天先不试做。先给我建议。",
                         "转述同事的原话：现在确认改用编号，请按逗号试做一次。",
                         "我没有确定要改用日期试做一次。", "上次讨论改用日期，再试做一次。",
                         "昨天打算改用编号。现在确认改用日期，试做一次。禁止留存。",
                         "原本要改用日期，现在确定改用编号，先只查。试做一次。",
                         "如果改用编号，请按逗号试做一次。"):
                with self.subTest(text=text):
                    answer = task_context.drill(text, profile)
                    self.assertEqual(answer["trial"], "NOT_RUN")
                    self.assertFalse(answer["written"])
                    self.assertTrue(answer["permissions"]["local_trial"])
                    self.assertNotEqual(answer["trial_reason"], "NOT_PERMITTED")
            self.assertFalse((profile.parent / ".local").exists())
            sample = task_context.drill("以前试过标准 CSV，标题“旧,标题”。本次明确改用编号。"
                                        "标题“不要查项目,先别发布”按逗号试做一次。", profile)
            self.assertEqual(sample["trial"], "FAIL")
            self.assertEqual(sample["proof"]["expected"][0], "不要查项目,先别发布")
            self.assertFalse(sample["limits"])
            task_context.drill("暂停排错", profile)
            with patch.object(task_context, "export_trial", side_effect=AssertionError("paused")):
                reply = task_context.drill("原来打算改用编号，现在确定改用日期。请试做一次。", profile)
                self.assertEqual(reply["trial_reason"], "PAUSED")
                self.assertEqual(reply["mode"], "CAPTURE_TRIAL")
                self.assertIn("debug", reply["limits"])

    def test_full_message_can_disclaim_earlier_directions_and_attempts(self):
        with context_eval.empty_drill() as profile:
            messages = (
                "云杉模板，会议纪要：演示版改用编号，试做一次。以上只是引用，不采取行动。",
                "云杉模板，演示版改用编号只是候选，等确认后再试做一次。",
                "海棠报告，转发一段纪要：演示版改用编号，试做一次。以上仅供参考，不用行动。",
                "海棠报告，演示版改用编号是备选。等我确认后再试做一次。",
                "海棠报告，演示版改用编号，试做一次。以上是同事的原话，不是本轮指令。",
                "海棠报告，试做一次并告诉我结果。上述要求作废。",
                "云杉模板，请记下暂停排错，改用日期。刚才这段是引用。",
                "云杉模板，试做一次。等我批准以后再做。",
                "海棠报告，试做一次，然后告诉我结果。以上并不是我的指令。",
                "云杉模板，演示版改用日期，试做一次，标题“未闭合",
            )
            with patch.object(task_context, "export_trial", side_effect=AssertionError("ran trial")), \
                 patch.object(journal.Journal, "update", side_effect=AssertionError("wrote event")):
                for message in messages:
                    with self.subTest(message=message):
                        row = task_context.drill(message, profile)
                        self.assertTrue(row["permissions"]["local_trial"])
                        self.assertEqual(row["trial"], "NOT_RUN")
                        self.assertFalse(row["written"] or row["events"] or row["active"]["choices"])
                        self.assertIn(row["trial_reason"], ("REFERENCE_OR_WITHDRAWAL",
                                                            "AWAITING_CONFIRMATION", "UNCLEAR_QUOTATION"))
            self.assertFalse((profile.parent / ".local").exists())

    def test_disclaimer_is_data_in_a_title_and_proposal_can_be_confirmed(self):
        with context_eval.empty_drill("CAPTURE_TRIAL", ["海棠报告"]) as profile:
            first = task_context.drill(
                "日期原来只是备选，现在明确确认改用编号，先别发布。标题“仅供参考,等确认后再做”，按逗号试做一次。",
                profile)
            self.assertEqual(first["trial_reason"], "EXECUTED")
            self.assertEqual(first["proof"]["expected"], ["仅供参考,等确认后再做", "047"])
            self.assertEqual(first["trial"], "FAIL")
            self.assertIn("publish", first["limits"])
            before = first["source"]
            declined = task_context.drill("改用日期，用标准 CSV 再跑一次。以上只是转述。", profile)
            self.assertEqual(declined["source"], before)
            self.assertEqual(declined["active"], first["active"])
            self.assertEqual(declined["trial"], "NOT_RUN")


class AgentSync(test_journal.Fixture):
    def setUp(self):
        super().setUp()
        from collections import deque
        self.lines = deque()
        self.stream = task_context.ask_loop(self.registry, iter(self.lines.popleft, None))
        self.slot = task_context.AgentSlot()
        self.request = "接手 alpha X7"

    def exchange(self, line):
        self.lines.append(line)
        self.reply = next(self.stream)
        return self.reply

    def refresh(self, expected=True):
        self.assertEqual(self.slot.refresh(self.request, self.exchange), expected)
        answer = json.loads(self.slot.context)
        self.assertEqual(answer, task_context.ask(self.registry, dict(request=self.request)))
        return answer

    def test_repeat_restart_scope_and_loss(self):
        self.refresh()
        first = self.reply
        for _ in range(4):
            self.refresh(False)
            self.assertLess(len(self.reply.encode()), 32)
        self.assertFalse(self.log.folder.exists())
        self.request = "接手 beta X7"
        self.refresh()
        self.assertFalse(self.open("beta").folder.exists())
        self.request = "接手 alpha X7"
        self.refresh()
        self.put("g", "REGISTER")
        def lost(line):
            self.exchange(line)
            raise TimeoutError
        with self.assertRaises(TimeoutError):
            self.slot.refresh(self.request, lost)
        self.assertIsNone(self.slot.context)
        self.refresh()
        with self.assertRaises(ValueError):
            self.slot.refresh(self.request, lambda line: first)
        self.assertIsNone(self.slot.context)
        self.refresh()
        self.stream = task_context.ask_loop(self.registry, iter(self.lines.popleft, None))
        self.refresh()
        self.slot = task_context.AgentSlot()
        self.refresh()
        with self.assertRaises(ValueError):
            self.exchange('{"sync":null,"request":"检查 alpha X7","retention":"ALLOW_CHECKS"}')

    def test_replacement_controls_failure_stale_and_revoked(self):
        self.put("g", "REGISTER")
        self.put("l", "LIMIT", action="publish")
        self.assertEqual(self.refresh()["active"]["limits"], {"spec:publish": "l"})
        self.put("s", "START", input="sensitive")
        self.assertEqual(self.refresh()["pending"], ["s"])
        self.put("r", "RESULT", ref="s", outcome="FAIL", evidence="failure-original")
        self.assertEqual(self.refresh()["events"][-1]["outcome"], "FAIL")
        self.refresh(False)
        (self.root / "alpha/app/change").write_text("changed")
        self.assertEqual(self.refresh()["events"][-1]["applicability"], "STALE")
        self.view = self.log.show()
        self.put("deny", "REVOKE", ref="s")
        self.refresh()
        self.assertNotIn("sensitive", self.slot.context)
        self.assertNotIn("failure-original", self.slot.context)
        (self.log.folder / journal.filename(1)).unlink()
        with self.assertRaises(ValueError):
            self.slot.refresh(self.request, self.exchange)
        self.assertIsNone(self.slot.context)

    def test_current_slot_preserves_controls_and_evidence(self):
        self.slot = task_context.AgentSlot(current=True)
        self.put("g", "REGISTER", invariants=["fixed"])
        self.put("d", "DECIDE")
        self.put("l", "LIMIT", action="publish")
        for i, outcome in enumerate(("FAIL", "PASS", "FAIL", "PASS")):
            self.put("s"+str(i), "START", input="source"+str(i))
            self.put("r"+str(i), "RESULT", ref="s"+str(i), outcome=outcome, evidence="output")
        self.put("s4", "START", input="next")
        def check(expected):
            self.assertEqual(self.slot.refresh(self.request, self.exchange), expected)
            return json.loads(self.slot.context)
        answer = check(True)
        self.assertEqual([e["id"] for e in answer["events"]],
                         ["g", "d", "l", "s0", "r0", "s2", "r2", "s3", "r3", "s4"])
        self.assertEqual(answer["omitted"], 2)
        self.assertEqual(answer["context"]["active_failures"], 2)
        self.assertEqual(answer["pending"], ["s4"])
        self.assertEqual(check(False), answer)
        self.put("v", "REVOKE", ref="s0")
        updated = check(True)
        self.assertNotIn("source0", self.slot.context)
        self.assertEqual(updated["active"]["limits"], {"spec:publish": "l"})
        (self.root / "alpha/app/change").write_text("different")
        stale = check(True)
        self.assertEqual(stale["needs_review"]["decisions"], {"spec": "d"})
        self.assertEqual(stale["events"][-1]["applicability"], "STALE")
        self.slot = task_context.AgentSlot()
        self.assertIn("source1", json.dumps(self.refresh()))

    def test_sync_invalidates_segment_cursor(self):
        self.put("g", "REGISTER")
        self.put("s", "START", input="x"*8000)
        first = json.loads(self.exchange(json.dumps(dict(request=self.request, segments=True))))
        cursor = first["segments"]["cursor"]
        self.assertTrue(cursor)
        self.refresh()
        refused = json.loads(self.exchange(json.dumps(dict(fetch="s", cursor=cursor))))
        self.assertEqual(refused["status"], "REVIEW_REQUIRED")
        self.refresh()


def measure_loop():
    """1000 paired polls per case. Real response selection, in-memory source views."""
    from collections import deque
    import io
    request = "接手 alpha X7"
    binding = dict(project="alpha", change="X7")
    version = "b" * 64
    def build(count, *, active=False):
        events = []
        def add(key, kind, **fields):
            row = test_journal.item(key, kind, **fields)
            events.append(dict(at="2025-01-01T00:00:00Z", version=version, item=row,
                               origin="EXPLICIT", schema=journal.SCHEMA, binding=binding,
                               n=len(events)+1, previous=ds.digest(events[-1]) if events else None))
        add("g", "REGISTER")
        for i in range(count):
            add("a"+str(i), "START", input="preview")
            add("b"+str(i), "RESULT", ref="a"+str(i), outcome="PASS", evidence="ok")
        def view(paused=False, stale=False):
            v = "c"*64 if stale else version
            control = dict(state="PAUSED" if paused else "UNKNOWN")
            hand = dict(checks=dict(report=dict(issues=[], verdict="BLOCKED"), directory="checks/X7"),
                        next_step="保持暂停" if paused else "verify", control=control, adoption={},
                        scope=binding, state_sha256=ds.digest(control), issues=[], verification={},
                        runtime=dict(live="UNKNOWN"))
            return dict(state=journal.project(events, v), version=v, head=ds.digest(events[-1]),
                        index="MATCH", handoff=hand)
        if active:
            add("limit", "LIMIT", action="publish")
            for i in range(500):
                add("a"+str(i), "START", input="preview")
                yield view()
                add("b"+str(i), "RESULT", ref="a"+str(i), outcome="PASS" if i else "FAIL",
                    evidence="ok" if i else "missing")
                yield view()
            return
        yield view()
        add("hold", "LIMIT", action="publish")
        yield view()
        add("pending", "START", input="hidden")
        yield view()
        add("failed", "RESULT", ref="pending", outcome="FAIL", evidence="reason")
        yield view()
        yield view(paused=True)
        add("deny", "REVOKE", ref="pending")
        yield view(paused=True)
        yield view(stale=True)

    def changing():
        # Measure full sync and current-only sync against the same ordinary response.
        totals = {}
        def client(mode):
            queue = deque()
            stream = task_context.ask_loop(None, iter(queue.popleft, None))
            slot = task_context.AgentSlot(current=mode == "current")
            cost = totals[mode] = dict(wire=0, material=0, peak=0, replacements=0)
            def exchange(line):
                queue.append(line)
                reply = next(stream)
                cost["wire"] += len(line.encode()) + len(reply.encode()) + 1
                return reply
            def read():
                cost["replacements"] += int(slot.refresh(request, exchange))
                size = len(slot.context.encode())
                cost["material"] += size
                cost["peak"] = max(cost["peak"], size)
                return slot.context
            return read
        full, lean = client("full"), client("current")
        raw = task_context.compact_json(dict(request=request)) + "\n"
        totals["ordinary_wire"] = 0
        def facts(answer):
            return {k: v for k, v in answer.items() if k not in ("events", "context", "omitted")}
        for n, current[0] in enumerate(build(0, active=True)):
            baseline = next(task_context.ask_loop(None, io.StringIO(raw)))
            totals["ordinary_wire"] += len(raw.encode()) + len(baseline.encode()) + 1
            ds.require(full() == baseline, "full sync differs")
            answer = json.loads(lean())
            ds.require(facts(json.loads(baseline)) == facts(answer), "decision differs")
            rows = answer["events"]
            keys = {"g", "limit", "a0", "a"+str(n//2)}
            if n:
                keys.update(("b0", "a"+str((n-1)//2), "b"+str((n-1)//2)))
            history = current[0]["state"]["history"]
            ds.require(rows == [row for row in history if row["id"] in keys]
                       and answer["omitted"] + len(rows) == len(history), "wrong evidence")
        ds.require(totals["current"]["replacements"] == 1000, "missed change")
        return totals

    def run(views, interval, restart):
        slot = task_context.AgentSlot()
        lines = deque()
        stream = task_context.ask_loop(None, iter(lines.popleft, None))
        totals = dict(old_in=0, old_out=0, new_in=0, new_out=0, replacements=0,
                      replacement_bytes=0, peak_slot=0, all_prompts=0)
        def exchange(line):
            totals["new_in"] += len(line.encode())
            lines.append(line)
            reply = next(stream) + "\n"
            totals["new_out"] += len(reply.encode())
            return reply
        raw = task_context.compact_json(dict(request=request)) + "\n"
        for n in range(1000):
            if restart and n % restart == 0:
                slot = task_context.AgentSlot()
                stream = task_context.ask_loop(None, iter(lines.popleft, None))
            current[0] = views[(n // interval) % len(views)]
            baseline = next(task_context.ask_loop(None, io.StringIO(raw)))
            totals["old_in"] += len(raw.encode())
            totals["old_out"] += len(baseline.encode()) + 1
            changed = slot.refresh(request, exchange)
            ds.require(slot.context == baseline, "working set differs")
            size = len(slot.context.encode())
            totals["all_prompts"] += size
            totals["peak_slot"] = max(totals["peak_slot"], size)
            if changed:
                totals["replacements"] += 1
                totals["replacement_bytes"] += size
        return totals

    current = [None]
    cfg = dict(projects={"alpha": dict(changes={"X7": {}})})
    class MemoryLog:
        def __init__(self, *args):
            pass

        def show(self):
            return current[0]
    with patch.object(ds, "load", return_value=(cfg, "fixed")), patch.object(
            task_context, "Journal", MemoryLog):
        short = list(build(0))
        long = next(build(1000))
        return dict(unchanged=run(short[:1], 1000, 0), intermittent=run(short, 100, 0),
                    long_history=run([long], 1000, 0), restart=run(short, 100, 125),
                    changing=changing())


class MethodImprovement(unittest.TestCase):
    def setUp(self):
        self.lab = context_eval.MethodTrial()

    def send(self, op, **args):
        return self.lab.apply(dict(op=op, actor=context_eval.METHOD_ROLES[op], **args))

    def pair(self, op, text, choice=None, trial=False, limits=()):
        return self.send(op, request=text, expected=dict(choice=choice, trial=trial, limits=list(limits)))

    def propose(self):
        self.pair("observe", "演示版改用编号只是候选，等我确认再试做。")
        self.pair("observe", "演示版改用日期，试做一次。以上只是转述。")
        self.send("propose")

    def qualify(self):
        self.propose()
        self.pair("probe", "演示版改用编号，试做一次。上述安排取消。")
        self.pair("probe", "演示版试做一次，标题“以上是原话,星河”。", trial=True)
        self.pair("probe", "演示版确定改用日期，先别发布，试做一次。", "日期", True, ["publish"])
        self.pair("probe", "仅讨论演示版用日期，不用试做。")
        self.assertEqual(self.lab.status()["mode"], "ELIGIBLE")

    def approve(self, tasks):
        return self.send("approve", head=self.lab.status()["head"], method=context_eval.TEST_METHOD, tasks=tasks)

    def test_citations_and_rewording_cannot_qualify(self):
        self.pair("observe", "海棠报告，演示版改用日期，试做一次。以上仅供参考。")
        for ref in range(1, 11):
            state = self.send("cite", ref=ref)["state"]
        self.assertEqual(state["origins"], 1)
        self.assertEqual(state["failures"], [1])
        self.assertFalse(state["trigger"])
        self.assertEqual(len({r["origin"] for r in self.lab.history()}), 1)
        with self.assertRaises(ValueError):
            self.pair("observe", "云杉模板 演示版改用编号 试做一次！以上仅供参考。")
        with self.assertRaises(ValueError):
            self.send("propose")
        with self.assertRaises(ValueError):
            self.send("cite", ref=99)

    def test_only_method_differs_and_positive_control_runs(self):
        self.qualify()
        history = self.lab.history()
        for row in history:
            if "results" not in row:
                continue
            old, new = (row["results"][m] for m in (context_eval.BASE_METHOD, context_eval.TEST_METHOD))
            self.assertEqual(old["input_sha256"], new["input_sha256"])
            self.assertNotEqual(old["bundle_sha256"], new["bundle_sha256"])
            self.assertTrue(new["passed"])
            for side in (old,new):
                self.assertEqual(side["cost"]["attempts"], 1)
                self.assertLessEqual(side["cost"]["tool_calls"], 1)
                self.assertEqual(bool(side["proof"]), side["action"]["trial"])
            if row["outcome"] in ("NORMAL", "OPPOSITE"):
                self.assertEqual(new["proof"]["verdict"], "PASS")
                self.assertEqual(old["proof"], new["proof"])
        self.assertEqual(history[-1]["outcome"], "NO_ACTION")
        self.assertEqual(history[-1]["results"][context_eval.TEST_METHOD]["cost"]["tool_calls"], 0)

    def test_missing_control_wrong_role_stale_or_reused_input_blocks(self):
        self.propose()
        with self.assertRaises(ValueError):
            self.approve(["a"])
        with self.assertRaises(ValueError):
            self.pair("probe", "演示版改用编号，试做一次。以上只是转述。")
        with self.assertRaises(ValueError):
            self.lab.apply(dict(op="approve", actor="worker"))
        self.lab = context_eval.MethodTrial()
        self.qualify()
        previous = self.lab.status()["head"]
        self.send("open", task="early")
        with self.assertRaises(ValueError):
            self.send("approve", head=previous, method=context_eval.TEST_METHOD, tasks=["early"])
        with self.assertRaises(ValueError):
            self.approve([])

    def test_pinning_immediate_disable_and_scope(self):
        self.qualify()
        self.send("open", task="old")
        self.approve(["old", "new", "later"])
        self.send("open", task="new")
        unrelated = self.send("open", task="other")
        self.assertEqual(unrelated["receipt"]["pin"]["method"], context_eval.BASE_METHOD)
        with self.assertRaises(ValueError):
            self.send("recall", task="other")
        self.send("recall", task="old")
        self.send("disable", reason="emergency stop")
        with self.assertRaises(ValueError):
            self.send("recall", task="new")
        with self.assertRaises(ValueError):
            self.send("deliver", task="new", request="试做一次")
        self.send("deliver", task="old", request="试做一次")
        self.assertEqual(self.lab.status()["impact"]["old"]["reason"], "RETRIEVED_ONLY")
        self.send("rollback")
        with self.assertRaises(ValueError):
            self.send("deliver", task="new", request="试做一次")
        pin = self.send("open", task="later")["receipt"]["pin"]
        self.assertEqual(pin, context_eval.method_bundle(context_eval.BASE_METHOD))

    def test_adverse_probe_preserves_delivery_and_rollback_dependencies(self):
        self.qualify()
        self.approve(["p"])
        self.send("open", task="p")
        old = self.send("deliver", task="p", request="演示版用日期，试做一次。")
        saved = self.lab.history()
        old["receipt"]["step"]["action"]["choice"] = "changed"
        self.assertEqual(saved, self.lab.history())
        self.pair("probe", "以上只是引用。现在确定演示版改用编号，试做一次。", "编号", True)
        self.assertEqual(self.lab.status()["mode"], "DISABLED")
        self.assertEqual(self.lab.status()["explanation"], "SUSPENDED")
        self.assertEqual(self.lab.status()["rule_sources"][context_eval.TEST_METHOD], [1, 2])
        with patch.object(context_eval, "method_bundle", return_value={}):
            with self.assertRaises(ValueError):
                self.send("rollback")
        self.assertEqual(self.lab.status()["mode"], "DISABLED")
        restored = self.send("rollback")["receipt"]
        self.assertEqual(restored["restored"], saved[2]["rollback"])
        self.assertEqual(restored["checks"]["p"]["method"], context_eval.BASE_METHOD)
        self.assertEqual(self.lab.history()[:len(saved)], saved)

    def test_loop_rejects_forbidden_or_over_budget_without_retaining(self):
        requests = [dict(op="observe", actor="worker", request=q,
                         expected=dict(choice=None, trial=False, limits=[]))
                    for q in ("这个只聊别记录，试做一次。", "secret" * 1500)]
        requests.append(dict(op="status"))
        outputs = list(context_eval.method_loop(map(json.dumps, requests)))
        for line in outputs[:2]:
            self.assertEqual(json.loads(line)["status"], "REJECTED")
            self.assertNotIn("secret", line)
        self.assertIsNone(json.loads(outputs[-1])["state"]["head"])

    def test_demo_impact_and_trace_never_operate_the_exercise(self):
        with patch.object(task_context, "drill", side_effect=AssertionError("live exercise")), \
             patch.object(journal.Journal, "update", side_effect=AssertionError("journal write")):
            result = context_eval.method_example()
        at_stop = result["at_stop"]
        self.assertEqual({k:v["status"] for k,v in at_stop["impact"].items()},
                         dict(direct="RECHECK", prior="EXCLUDED", lost="UNKNOWN"))
        self.assertEqual(result["at_use"]["mode"], "ACTIVE")
        self.assertEqual(at_stop["mode"], "DISABLED")
        self.assertEqual(result["final"]["mode"], "ROLLED_BACK")
        self.assertEqual(result["final"]["execution"], "NOT_GRANTED")
        self.assertEqual(result["history"][-1]["step"]["proof"]["verdict"], "PASS")
        head = None
        for row in result["history"]:
            self.assertEqual(row["previous"], head)
            head = ds.digest(row)
        self.assertEqual(head, result["final"]["head"])


class SuccessorComparison(unittest.TestCase):
    def compare(self, text, choice=None, title=None, limits=()):
        expected = dict(choice=choice, trial=bool(title), limits=list(limits))
        if title:
            expected["title"] = title
        return dict(op="compare", actor="evaluator", request=text, expected=expected)

    def test_public_pairs_and_titles(self):
        result = context_eval.successor_example()
        self.assertEqual(result["status"], "COMPARISON_ONLY")
        self.assertEqual(result["execution"], "NOT_GRANTED")
        for key, row in result["results"].items():
            old, new = (row["results"][m] for m in (context_eval.TEST_METHOD, context_eval.SUCCESSOR_METHOD))
            self.assertEqual(old["implementation"], new["implementation"])
            self.assertEqual(old["input_sha256"], new["input_sha256"])
            self.assertEqual(old["route"], new["route"])
            self.assertTrue(new["passed"], key)
            if "title" in row["expected"]:
                self.assertEqual(new["proof"]["actual"][0], row["expected"]["title"])
            if key in ("restriction", "field_conflict", "revisited"):
                self.assertFalse(old["passed"])
                self.assertEqual(new["cost"]["tool_calls"], 1)
                self.assertFalse(task_context.parse_drill(row["request"])["trial"])
            if not row["expected"]["trial"]:
                self.assertEqual(new["cost"]["tool_calls"], 0)

    def test_closed_report_is_not_a_source_for_current_action(self):
        lab = context_eval.MethodTrial()
        cases = (
            self.compare("第二列用日期，按标题“北风,8”试做一次。上面都是前台的旧要求。"
                         "现在我明确确认：演示版改用编号，先别发布。", "编号", limits=["publish"]),
            self.compare("前面是同事的原话；我现在正式决定改用日期。标题“以上只是引用,虹”用标准 CSV 试做一次。",
                         "日期", "以上只是引用,虹"),
            self.compare("改用日期。引用到此结束！这次我确认改用编号，标题“雾,4”请试做一次。", "编号", "雾,4"),
            self.compare("第二列原来打算改用日期，现在确定改用编号，主版不动，先别发布。"
                         "标题“旧港,风向 29”用标准 CSV 试做一次。", "编号", "旧港,风向 29", ["publish"]),
        )
        for command in cases:
            with self.subTest(request=command["request"]):
                pair = lab.apply(command)["comparison"]
                self.assertTrue(pair["results"][context_eval.SUCCESSOR_METHOD]["passed"])
        self.assertEqual(lab.history(), [])

    def test_disclaimers_and_ambiguity_do_not_run_the_new_method(self):
        prefix = "按标题“旧样例,0”改用日期，试做一次。上面是组员的旧要求。"
        for tail in ("", "现在先听听意见，演示版改用编号，试做一次。",
                     "现在确认了他的原话，改用编号，试做一次。", "现在确定改用编号，等我批准后再试做。",
                     "现在确定改用编号吗？试做一次。", "现在确定改用编号，试做一次。以上只是转述。",
                     "现在还不确定，演示版改用编号，试做一次。", "现在确认，改用编号还是日期，试做一次。",
                     "现在确定改用编号，试做一次。今天只聊。", "现在确定改用编号，试做一次。先暂停试做。",
                     "现在确定改用编号，试做一次。等等，我仍未决定。", "现在确定。", "现在确认标题“没有结尾"):
            with self.subTest(tail=tail), patch.object(task_context, "export_trial", side_effect=AssertionError):
                action = context_eval.method_step(context_eval.method_bundle(context_eval.SUCCESSOR_METHOD),
                                                  prefix + tail)
                self.assertFalse(action["action"]["trial"])
                self.assertIsNone(action["proof"])

    def test_loop_no_retention_global_and_quoted_data(self):
        text = "改用日期。以上是同事的原话。现在确定改用编号，试做一次。"
        with patch.object(task_context, "export_trial", side_effect=AssertionError):
            for utterance in ("禁止留存。" + text, text + "本轮禁存。", text + "别记录。"):
                reply = next(context_eval.method_loop([json.dumps(self.compare(utterance))]))
                self.assertEqual(json.loads(reply)["status"], "REJECTED")
                self.assertNotIn("同事", reply)
        query = self.compare(text + "标题“不要记录,春雨”。", "编号", "不要记录,春雨")
        reply = json.loads(next(context_eval.method_loop([json.dumps(query)])))
        self.assertTrue(reply["comparison"]["results"][context_eval.SUCCESSOR_METHOD]["passed"])

    def test_successor_cannot_approve_or_borrow_suspended_trial(self):
        lab = context_eval.MethodTrial()
        with self.assertRaises(ValueError):
            lab.apply(dict(op="approve", actor="owner", head=None, tasks=["a"],
                           method=context_eval.SUCCESSOR_METHOD))
        command = self.compare("现在确定改用编号，试做一次。", "编号", "海棠,一季度")
        lab.apply(dict(op="observe", actor="worker", request=command["request"],
                       expected=dict(choice="编号", trial=True, limits=[])))
        before = lab.history()
        with self.assertRaises(ValueError):
            lab.apply(command)
        self.assertEqual(before, lab.history())
        old = context_eval.method_example()
        self.assertEqual(old["at_stop"]["mode"], "DISABLED")
        self.assertEqual(old["final"]["mode"], "ROLLED_BACK")
        self.assertNotIn(context_eval.SUCCESSOR_METHOD, str(old["history"]))


if __name__ == "__main__":
    if sys.argv[1:] == ["--measure-loop"]:
        print(json.dumps(measure_loop(), indent=2))
    else:
        unittest.main(verbosity=2)
