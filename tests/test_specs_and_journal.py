"""Tests for specification adoption vs drafts, Markdown link/anchor checks, decoupled journal snapshots, and tamper detection."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from helpers import git_init_sample
from devstatus.errors import BlockedError, IntegrityError
from devstatus.journal import SNAPSHOT_INTERVAL, TaskJournal
from devstatus.specs import inspect_specs, record_spec_decision
from devstatus.store import init_store
from devstatus.tasks import create_task


class SpecsAndJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        git_init_sample(
            self.repo,
            {
                "docs/arch.md": "# Architecture\n\n## Storage Layer\nDetails here.\n",
                "src/app.py": "X = 1\n",
            },
        )
        self.store, _ = init_store(self.repo)
        create_task(self.store, "T-01", "Build storage", required_specs=["spec"])

    def test_draft_never_overrides_adopted_spec_and_markdown_links_checked(self) -> None:
        # Broken anchor link must block ADOPT!
        bad_spec = self.repo / "docs" / "bad-spec.md"
        bad_spec.write_text("# Spec\nSee [storage](arch.md#non-existent-heading).\n")
        with self.assertRaises(BlockedError) as ctx:
            record_spec_decision(self.store, "T-01", source_file=bad_spec, kind="ADOPT")
        self.assertEqual(ctx.exception.code, "SPEC_MARKDOWN_INVALID")

        # Valid anchor link succeeds
        good_v1 = self.repo / "docs" / "spec-v1.md"
        good_v1.write_text("# Export Spec v1\nAlign with [storage](arch.md#storage-layer).\n")
        record_spec_decision(self.store, "T-01", source_file=good_v1, kind="ADOPT", version="v1", copy_into_task=False)

        # Later DRAFT v2 must NOT replace ADOPTED v1!
        draft_v2 = self.repo / "docs" / "spec-v2-draft.md"
        draft_v2.write_text("# Export Spec v2 (Draft)\nExperimental ideas.\n")
        record_spec_decision(self.store, "T-01", source_file=draft_v2, kind="DRAFT", version="v2", copy_into_task=False)

        view = inspect_specs(self.store, "T-01", required_purposes=["spec"])
        self.assertEqual(view["status"], "OK")
        self.assertEqual(view["purposes"]["spec"]["current_version"], "v1")
        self.assertEqual(view["purposes"]["spec"]["latest_draft"]["version"], "v2")

        # Mutating an in-place adopted spec without re-adopting flags SPEC_DRIFT
        good_v1.write_text("# Export Spec v1 (silently altered!)\n")
        drifted = inspect_specs(self.store, "T-01", required_purposes=["spec"])
        self.assertEqual(drifted["status"], "INCOMPLETE")
        self.assertEqual(drifted["issues"][0]["code"], "SPEC_DRIFT")

    def test_journal_cursor_survives_code_edits_and_uses_periodic_snapshots(self) -> None:
        journal = TaskJournal(self.store, "T-01")
        initial = journal.show()
        cur = initial["cursor"]

        # Edit workspace code file -> journal cursor MUST STILL WORK (Cursor pain point #1 fixed!)
        (self.repo / "src" / "app.py").write_text("X = 999\n")
        res = journal.append({"kind": "CHOOSE", "object": "parser", "text": "Use streaming CSV"}, cursor=cur)
        self.assertEqual(res["write"], "APPENDED")
        cur = res["cursor"]

        # Append enough events to cross SNAPSHOT_INTERVAL (50) and trigger snapshot.json
        for i in range(SNAPSHOT_INTERVAL + 5):
            res = journal.append({"kind": "NOTE", "text": f"Progress step {i}"}, cursor=cur)
            cur = res["cursor"]

        self.assertTrue(journal.snapshot_path.is_file())

        reloaded = TaskJournal(self.store, "T-01").show()
        self.assertEqual(reloaded["count"], SNAPSHOT_INTERVAL + 6)
        self.assertEqual(reloaded["cursor"], cur)

        # Deleting or editing the committed copy of a local event cannot rewrite history:
        # the machine-local mirror wins and the edit is reported.
        journal.snapshot_path.unlink()
        victim = sorted(journal.folder.glob("*.json"))[0]
        victim.unlink()
        self.assertEqual(TaskJournal(self.store, "T-01").show()["count"], SNAPSHOT_INTERVAL + 6)
        edited = sorted(journal.folder.glob("*.json"))[0]
        edited.write_text(edited.read_text().replace("Progress", "Rewritten"))
        view = TaskJournal(self.store, "T-01").show()
        self.assertEqual(view["state"]["integrity_warnings"], [{"id": edited.stem, "code": "EDITED_COPY_RESTORED"}])
        self.assertFalse(any("Rewritten" in r["text"] for r in view["state"]["history"]))

        # Corrupting the protected machine-local mirror is fatal (exit 5).
        mirror_file = sorted(journal.mirror.glob("*.json"))[0]
        mirror_file.write_text("{broken")
        with self.assertRaises(IntegrityError):
            TaskJournal(self.store, "T-01").show()

    def test_bitemporal_replay_and_attempt_locking(self) -> None:
        journal = TaskJournal(self.store, "T-01")
        journal.append(
            {
                "id": "lim-future",
                "kind": "LIMIT",
                "object": "task",
                "action": "publish",
                "text": "Code freeze starts tomorrow",
                "effective_at": "2099-01-01T00:00:00Z",
            }
        )
        now_view = journal.show()
        self.assertEqual(now_view["state"]["limits"], {})
        self.assertIn("lim-future", now_view["state"]["scheduled"])

        future_view = journal.show(as_of="2099-06-01T00:00:00Z")
        self.assertIn("task:publish", future_view["state"]["limits"])

        # Paired START blocks duplicate START on same object until RESULT recorded
        journal.append({"id": "try-1", "kind": "START", "object": "export", "text": "Run benchmark"})
        with self.assertRaises(BlockedError) as blk:
            journal.append({"id": "try-2", "kind": "START", "object": "export", "text": "Duplicate run"})
        self.assertEqual(blk.exception.code, "UNRESOLVED_ATTEMPT")

        journal.append({"id": "res-1", "kind": "RESULT", "object": "export", "ref": "try-1", "outcome": "PASS", "text": "Done"})
        self.assertEqual(journal.show()["state"]["pending"], [])


if __name__ == "__main__":
    unittest.main()
