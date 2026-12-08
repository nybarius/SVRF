"""The configured command's exact merge read reaches admission and the fold."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fakes import git
from svrf.admission import Admission
from svrf.admission_attempt import AdmissionAttempt, native_heads
from svrf.admission_retry import source_identity
from svrf.daemon import Daemon
from svrf.errors import ReadFailed
from svrf.git import RealGit
from svrf import rules
from svrf.train import Train
from svrf.tree_provider import TreeCommand


class NativeMergeRead(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.work = self.root / "repo"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        self.path = self.work / "example.py"
        self.path.write_text("def f(): return 0\ndef g(): return 0\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", "base")
        self.common = git(self.work, "rev-parse", "HEAD")
        self.path.write_text("def f(): return 1\ndef g(): return 0\n")
        git(self.work, "commit", "-qam", "main change")
        self.base = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-qb", "topic", self.common)
        self.path.write_text("def f(): return 0\ndef g(): return 2\n")
        git(self.work, "commit", "-qam", "head change")
        self.head = git(self.work, "rev-parse", "HEAD")
        self.path.write_text("def f(): return 1\ndef g(): return 2\n")
        git(self.work, "add", ".")
        self.tree = git(self.work, "write-tree")
        git(self.work, "reset", "-q", "--hard", self.head)
        self.repo = RealGit(self.work)
        self.original = self.repo.merge_preview(self.base, self.head)
        self.assertEqual(self.original["status"], "CONFLICT")
        self.before = self.snapshot()
        environment = patch.dict(os.environ, {"METON_MERGE_PROJECT": str(self.root / "project")})
        environment.start()
        self.addCleanup(environment.stop)

    def snapshot(self):
        return (git(self.work, "show-ref"), (self.work / ".git" / "index").read_bytes(),
                self.path.read_bytes(), git(self.work, "rev-parse", "HEAD"))

    def provider(self, status="CLEAN", *, mutate="", code=None):
        # These are protocol fixtures. They exercise the original process owner,
        # receiver, Git object reader and commit writer, not a replacement merger.
        source = "import json,os\n" + (
            "value = {'status': " + repr(status) + ", 'base': os.environ['SVRF_MERGE_THEIRS'], "
            "'head': os.environ['SVRF_MERGE_OURS'], 'ancestor_override': None, "
            "'lane_order': [os.environ['SVRF_MERGE_OURS'], os.environ['SVRF_MERGE_THEIRS']], "
            "'tree': " + repr(self.tree if status == "CLEAN" else None) + ", "
            "'conflicts': " + repr(["example.py"] if status == "CONFLICT" else []) + ", "
            "'witness': {'key': 'python:f', 'ours': {'present': True, 'value': 'return 1'}, "
            "'theirs': {'present': True, 'value': 'return 2'}}}\n")
        if status == "UNOBSERVED":
            source += "value['read_failure'] = 'READER_SOURCE_UNOBSERVED'\n"
        source += mutate + "\nprint(json.dumps(value))\n"
        source += "raise SystemExit(" + str(code if code is not None else
                                            {"CLEAN": 0, "CONFLICT": 1, "UNOBSERVED": 126}[status]) + ")\n"
        command = shlex.quote(sys.executable) + " -c " + shlex.quote(source)
        return TreeCommand(command, self.work, timeout=10)

    def enrollment(self):
        address = self.root / "project" / "lines" / "merge-tree" / self.head
        address.mkdir(parents=True)

    def no_text(self, *args, **kwargs):
        raise AssertionError("text merge was consulted after an observed provider return")

    def test_structured_clean_reaches_admission_command_despite_original_text_conflict(self):
        marker = self.root / "command-ran"
        command = shlex.quote(sys.executable) + " -c " + shlex.quote(
            "from pathlib import Path; Path(" + repr(str(marker)) + ").touch()")
        self.repo.merge_preview = self.no_text
        result = Admission(self.repo, tree_provider=self.provider(), command=command)(self.head, self.base)
        self.assertEqual(result["verdict"], "MERGEABLE")
        self.assertEqual(result["residuals"], [])
        self.assertEqual(result["merge"]["tree"], self.tree)
        self.assertEqual(result["native_tree_head"], self.head)
        self.assertTrue(marker.exists())
        self.assertEqual(self.snapshot(), self.before)

    def test_exact_conflict_stays_in_admission_receipt_and_skips_command(self):
        self.repo.merge_preview = self.no_text
        result = Admission(self.repo, tree_provider=self.provider("CONFLICT"), command="exit 99")(
            self.head, self.base)
        self.assertEqual(result["verdict"], "HELD")
        self.assertEqual(result["residuals"], ["merge:CONFLICT:example.py"])
        self.assertEqual(result["checks_not_run"], ["admission_command"])
        self.assertEqual(result["merge"]["witness"]["ours"]["value"], "return 1")
        self.assertEqual(result["merge"]["witness"]["theirs"]["value"], "return 2")
        self.assertEqual(self.snapshot(), self.before)

    def test_unavailable_read_is_retry_with_original_receipt_never_hold(self):
        self.repo.merge_preview = self.no_text
        with self.assertRaises(ReadFailed) as raised:
            Admission(self.repo, tree_provider=self.provider("UNOBSERVED"), command="exit 99")(
                self.head, self.base)
        self.assertIn("READER_SOURCE_UNOBSERVED", raised.exception.reason)
        self.assertEqual(raised.exception.read_basis["merge"]["witness"]["key"], "python:f")
        self.assertEqual(self.snapshot(), self.before)

    def test_wrong_occurrence_or_exit_cannot_supply_a_tree(self):
        mutations = ["value['head'] = 'foreign'", "value['base'] = 'foreign'",
                     "value['ancestor_override'] = 'foreign'", "value['lane_order'].reverse()",
                     "value['tree'] = 'not-a-tree'", "value['tree'] = 'f' * 40"]
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(ReadFailed):
                Admission(self.repo, tree_provider=self.provider(mutate=mutation))(self.head, self.base)
        with self.assertRaises(ReadFailed):
            Admission(self.repo, tree_provider=self.provider(code=1))(self.head, self.base)
        self.assertEqual(self.snapshot(), self.before)

    def test_enrolled_command_loss_or_malformed_return_has_no_text_fallback(self):
        self.enrollment()
        for command in ("true", "printf 'not-json\\n'", "exit 126"):
            with self.subTest(command=command), self.assertRaises(ReadFailed):
                Admission(self.repo, tree_provider=TreeCommand(command, self.work))(
                    self.head, self.base)
        with self.assertRaises(ReadFailed):
            Admission(self.repo)(self.head, self.base)
        self.assertEqual(self.snapshot(), self.before)

    def test_duplicate_json_keys_are_an_unavailable_read(self):
        self.enrollment()
        command = "printf '%s\\n' " + shlex.quote('{"status":"CLEAN","status":"CONFLICT"}')
        with self.assertRaises(ReadFailed):
            Admission(self.repo, tree_provider=TreeCommand(command, self.work))(self.head, self.base)

    def test_native_fold_commits_returned_tree_with_original_parents_without_text_merge(self):
        self.repo.union_step = self.no_text
        owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                      tree_provider=self.provider())
        step, record = owner.merge_step(self.base, self.head, "native preview", native_required=True)
        self.assertEqual(step.status, "CLEAN")
        self.assertEqual(step.tree, self.tree)
        self.assertEqual(self.repo.tree(step.commit), self.tree)
        self.assertEqual(self.repo.parents(step.commit), [self.head, self.base])
        self.assertTrue(record["native_tree_required"])
        self.assertEqual(record["merge"]["tree"], self.tree)
        self.assertEqual(self.snapshot(), self.before)

    def test_native_fold_conflict_and_read_failure_preserve_the_exact_return(self):
        self.repo.union_step = self.no_text
        for status, expected in (("CONFLICT", "CONFLICT"), ("UNOBSERVED", "FAILED")):
            with self.subTest(status=status):
                owner = Train(self.repo, object(), object(), receipts=self.root / status,
                              tree_provider=self.provider(status))
                step, record = owner.merge_step(self.base, self.head, "preview", native_required=True)
                self.assertEqual(step.status, expected)
                self.assertIsNone(step.commit)
                self.assertEqual(record["merge"]["status"], status)
                self.assertEqual(record["merge"]["witness"]["theirs"]["value"], "return 2")
        self.assertEqual(self.snapshot(), self.before)

    def test_legacy_unenrolled_tree_id_keeps_original_admission(self):
        provider = TreeCommand("printf '%s\\n' " + self.tree, self.work)
        result = Admission(self.repo, tree_provider=provider)(self.head, self.base)
        self.assertEqual(result["verdict"], "HELD")
        self.assertEqual(result["residuals"], ["merge:CONFLICT:example.py"])


class ReceiptBoundary(unittest.TestCase):
    """Decoder and real Git controls independent of command-process availability."""

    setUp = NativeMergeRead.setUp
    snapshot = NativeMergeRead.snapshot
    no_text = NativeMergeRead.no_text

    def receipt(self, status="CLEAN"):
        value = {"status": status, "base": self.base, "head": self.head,
                 "ancestor_override": None, "lane_order": [self.head, self.base],
                 "tree": self.tree if status == "CLEAN" else None,
                 "conflicts": ["example.py"] if status == "CONFLICT" else [],
                 "witness": {"key": "python:f", "ours": [True, "left\r\n\u0000"],
                             "theirs": [True, "right\n\u03bb"]}}
        if status == "UNOBSERVED":
            value["read_failure"] = "READER_SOURCE_UNOBSERVED"
        return value

    def receive(self, value, *, code=None):
        return TreeCommand("unused", self.work)._receive(self.head, self.base,
            {"CLEAN": 0, "CONFLICT": 1, "UNOBSERVED": 126}[value["status"]] if code is None else code,
            json.dumps(value), "")

    def supplied(self, status="CLEAN"):
        owner = self
        class ReturnedReceipt:
            def observe(self, ours, theirs, **kwargs):
                owner.assertEqual((ours, theirs), (owner.head, owner.base))
                return owner.receive(owner.receipt(status))
        return ReturnedReceipt()

    def test_clean_conflict_and_unavailable_keep_the_complete_original_json(self):
        for status in ("CLEAN", "CONFLICT", "UNOBSERVED"):
            with self.subTest(status=status):
                value = self.receipt(status)
                self.assertEqual(self.receive(value), value)
        self.assertEqual(self.snapshot(), self.before)

    def test_occurrence_exit_path_tree_and_duplicate_controls(self):
        controls = ({"base": "foreign"}, {"head": "foreign"},
                    {"ancestor_override": self.common}, {"lane_order": [self.base, self.head]},
                    {"tree": "f" * 40}, {"tree": self.head}, {"conflicts": ["example.py"]})
        for changed in controls:
            with self.subTest(changed=changed):
                value = {**self.receipt(), **changed}
                read = self.receive(value)
                self.assertEqual(read["status"], "UNOBSERVED")
                self.assertEqual(read["provider_return"], value)
        self.assertEqual(self.receive(self.receipt(), code=1)["status"], "UNOBSERVED")
        read = TreeCommand("unused", self.work)._receive(self.head, self.base, 0,
                    '{"status":"CLEAN","status":"CONFLICT"}', "")
        self.assertEqual(read["status"], "UNOBSERVED")

    def test_admission_receives_native_clean_and_conflict_before_text(self):
        self.repo.merge_preview = self.no_text
        for status, verdict in (("CLEAN", "MERGEABLE"), ("CONFLICT", "HELD")):
            with self.subTest(status=status):
                read = Admission(self.repo, tree_provider=self.supplied(status))(self.head, self.base)
                self.assertEqual(read["verdict"], verdict)
                self.assertEqual(read["merge"], self.receipt(status))
                self.assertEqual(read["native_tree_head"], self.head)

    def test_admission_unavailable_keeps_its_original_witness(self):
        self.repo.merge_preview = self.no_text
        with self.assertRaises(ReadFailed) as raised:
            Admission(self.repo, tree_provider=self.supplied("UNOBSERVED"))(self.head, self.base)
        self.assertEqual(raised.exception.read_basis["merge"], self.receipt("UNOBSERVED"))

    def test_fold_materializes_the_original_tree_without_a_second_merge(self):
        self.repo.union_step = self.no_text
        owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                      tree_provider=self.supplied(), pr_comments=False, status_checks=False)
        step, record = owner.merge_step(self.base, self.head, "preview", native_required=True)
        self.assertEqual((step.status, step.tree), ("CLEAN", self.tree))
        self.assertEqual(self.repo.parents(step.commit), [self.head, self.base])
        self.assertEqual(self.repo.tree(step.commit), self.tree)
        self.assertEqual(record["merge"], self.receipt())
        self.assertEqual(self.snapshot(), self.before)

    def test_planning_refusal_retains_the_pair_after_no_family_is_created(self):
        self.repo.union_step = self.no_text
        owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                      tree_provider=self.supplied("CONFLICT"), pr_comments=False, status_checks=False)
        owner.rows[1] = {"number": 1, "head_sha": self.head, "head_ref": "topic"}
        self.assertIsNone(owner.plan([1], self.base))
        self.assertEqual(owner.receipt["prs"]["1"]["merge"], self.receipt("CONFLICT"))
        self.assertEqual(owner.receipt["holds"][0]["paths"], ["example.py"])
        self.assertEqual(self.snapshot(), self.before)

    def test_native_pair_conflict_cannot_be_sent_to_textual_union_repair(self):
        self.repo.union = lambda path: True
        read = Admission(self.repo, tree_provider=self.supplied("CONFLICT"))(self.head, self.base)
        self.assertEqual(rules.admission_decision(read, self.repo.union), ("HOLD", None))
        legacy = {"verdict": "HELD", "residuals": ["merge:CONFLICT:example.py"]}
        self.assertEqual(rules.admission_decision(legacy, self.repo.union), ("REPAIR", "UNION_CONFLICT"))

    def test_pair_prefilter_uses_the_same_read_and_keeps_native_union_conflicts(self):
        self.repo.merge_preview = self.no_text
        rows = [{"number": 1, "head_sha": self.base}, {"number": 2, "head_sha": self.head}]
        clean = self.repo.pairs(rows, self.common, tree_provider=self.supplied())
        self.assertEqual(clean["conflicts"], [])
        self.assertEqual(clean["unreadable"], [])
        self.assertEqual(clean["observations"][0]["merge"], self.receipt())
        refused = self.repo.pairs(rows, self.common, tree_provider=self.supplied("CONFLICT"))
        self.assertEqual(refused["conflicts"][0]["merge"], self.receipt("CONFLICT"))
        selected, _ = rules.choose_families([1, 2], refused["conflicts"], [], lambda path: True)
        self.assertEqual(len(selected), 1)
        unread = self.repo.pairs(rows, self.common, tree_provider=self.supplied("UNOBSERVED"))
        self.assertEqual(unread["unreadable"][0]["merge"], self.receipt("UNOBSERVED"))

    def test_required_fold_and_pair_cannot_downgrade_to_a_plain_tree_id(self):
        tree = self.tree
        class Legacy:
            def observe(self, *args, **kwargs):
                return {"status": "LEGACY", "tree": tree, "conflicts": []}
        self.repo.union_step = self.no_text
        self.repo.merge_preview = self.no_text
        owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                      tree_provider=Legacy(), pr_comments=False, status_checks=False)
        step, record = owner.merge_step(self.base, self.head, "preview", native_required=True)
        self.assertEqual(step.status, "FAILED")
        self.assertIn("PROVIDER_OBSERVATION_REQUIRED", step.reason)
        self.assertEqual(record["merge"]["provider_return"]["tree"], self.tree)
        rows = [{"number": 1, "head_sha": self.base},
                {"number": 2, "head_sha": self.head, "native_tree_head": self.head}]
        pairs = self.repo.pairs(rows, self.common, tree_provider=Legacy())
        self.assertEqual(pairs["conflicts"], [])
        self.assertEqual(pairs["unreadable"][0]["merge"]["status"], "UNOBSERVED")
        absent = self.repo.pairs(rows, self.common)
        self.assertEqual(absent["conflicts"], [])
        self.assertEqual(absent["unreadable"][0]["reason"], "PROVIDER_NOT_CONFIGURED")

    def test_same_head_snapshot_and_restart_keep_the_observed_requirement_without_address(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        git(self.work, "remote", "add", "origin", str(self.work))
        git(self.work, "update-ref", "refs/pull/1/head", self.head)
        receipts = self.root / "receipts"
        row = {"number": 1, "headRefOid": self.head, "headRefName": "topic"}
        owner = Train(self.repo, object(), object(), receipts=receipts, tree_provider=self.supplied(),
                      pr_comments=False, status_checks=False)
        owner.snapshot([1], [dict(row)])
        self.assertIsNotNone(owner.plan([1], self.base))
        owner.snapshot([1], [dict(row)])
        self.assertEqual(owner.rows[1]["native_tree_head"], self.head)
        restarted = Train(self.repo, object(), object(), receipts=receipts,
                          pr_comments=False, status_checks=False)
        restarted.snapshot([1], [dict(row)])
        self.assertEqual(restarted.rows[1]["native_tree_head"], self.head)
        step, _ = restarted.merge_step(self.base, self.head, "preview", native_required=True)
        self.assertEqual(step.status, "FAILED")
        self.assertIn("PROVIDER_NOT_CONFIGURED", step.reason)

    def test_original_admission_record_carries_requirement_into_repeated_read(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        state = self.root / "state"
        first = Admission(self.repo, tree_provider=self.supplied())(self.head, self.base)
        attempt = AdmissionAttempt(state, 1, self.head, self.base)
        attempt.update(result=first, finished_at=1, terminal_at=1)
        row = {"number": 1, "headRefOid": self.head}
        retained = native_heads(state, [row])
        self.assertEqual(retained, {1: self.head})
        row["native_tree_head"] = retained[1]
        tree = self.tree
        class Legacy:
            def observe(self, *args, **kwargs):
                return {"status": "LEGACY", "tree": tree, "conflicts": []}
        self.repo.merge_preview = self.no_text
        admission = Admission(self.repo, tree_provider=Legacy())
        daemon = Daemon(self.repo, object(), object(), admission, state_dir=state,
                        receipts=self.root / "receipts")
        value, failure = daemon._read_admission(row, self.base)
        self.assertIsNone(value)
        self.assertIsInstance(failure, ReadFailed)
        self.assertIn("PROVIDER_OBSERVATION_REQUIRED", failure.reason)
        changed = {"number": 1, "headRefOid": self.base}
        self.assertEqual(native_heads(state, [changed]), {})

    def test_reader_revision_reopens_same_base_conflict_through_existing_source_fingerprint(self):
        provider = TreeCommand("first-command", self.work)
        admission = Admission(self.repo, tree_provider=provider)
        row = {"number": 1, "headRefOid": self.head}
        before = source_identity(admission, 1, self.head, self.base)
        daemon = Daemon(self.repo, object(), object(), admission, state_dir=self.root / "state",
                        receipts=self.root / "receipts")
        held = {"head": self.head, "base_sha": self.base, "native_conflict_base": self.base,
                "watch_digest": "original-watch", "reason": "ADMISSION_HELD",
                "admission_source": daemon._admission_binding(before)}
        self.assertEqual(daemon.watch_digest(held, row, {"sha": self.base}), "original-watch")
        provider.command = "second-command"
        self.assertNotEqual(daemon.watch_digest(held, row, {"sha": self.base}), "original-watch")
        provider.command = "first-command"
        def changed_reader(*args, **kwargs):
            return {"status": "UNOBSERVED"}
        with patch.object(provider, "_receive", changed_reader):
            changed = source_identity(admission, 1, self.head, self.base)
            self.assertNotEqual(before["command_fingerprint"], changed["command_fingerprint"])
            self.assertNotEqual(daemon.watch_digest(held, row, {"sha": self.base}), "original-watch")

    def test_missing_history_is_empty_but_unreadable_history_is_not_absence(self):
        state = self.root / "state"
        rows = [{"number": 1, "headRefOid": self.head}]
        self.assertEqual(native_heads(state, rows), {})
        state.mkdir()
        history = state / "admission-attempts"
        history.write_text("not a directory\n")
        with self.assertRaises(ReadFailed) as wrong_kind:
            native_heads(state, rows)
        self.assertIn("NotADirectoryError", wrong_kind.exception.reason)
        history.unlink()
        history.mkdir()
        (history / "original.json").write_text("not json\n")
        with self.assertRaises(ReadFailed):
            native_heads(state, rows)


if __name__ == "__main__":
    unittest.main()
