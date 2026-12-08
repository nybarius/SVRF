"""The configured command's exact merge read reaches admission and the fold."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fakes import git
from svrf.admission import Admission
from svrf.admission_attempt import AdmissionAttempt, native_heads
from svrf.admission_retry import source_identity
from svrf.config import from_dict
from svrf.daemon import Daemon
from svrf.errors import ReadFailed
from svrf.git import RealGit
from svrf.localhub import LocalHub
from svrf import replay, rules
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
            "'head': os.environ['SVRF_MERGE_OURS'], 'ancestor_override': os.environ.get('SVRF_MERGE_ANCESTOR'), "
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

    def test_original_process_owner_transports_the_exact_replay_ancestor(self):
        read = self.provider().observe(self.base, self.head, required=True, ancestor_override=self.common)
        self.assertEqual(read["status"], "CLEAN", json.dumps(read, sort_keys=True))
        self.assertEqual((read["head"], read["base"], read["ancestor_override"]),
                         (self.base, self.head, self.common))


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

    def test_required_fold_cannot_consult_text_with_a_propose_only_provider(self):
        class OldProvider:
            def propose(self, *args, **kwargs):
                raise AssertionError("propose cannot stand in for the required observation")
        self.repo.union_step = self.no_text
        owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                      tree_provider=OldProvider(), pr_comments=False, status_checks=False)
        step, record = owner.merge_step(self.base, self.head, "preview", native_required=True)
        self.assertEqual(step.status, "FAILED")
        self.assertEqual(record["merge"]["read_failure"], "PROVIDER_OBSERVATION_REQUIRED")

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

    def test_original_attempt_publication_retains_native_observation_and_restart(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        self.repo.merge_preview = self.no_text
        for status in ("CLEAN", "CONFLICT", "UNOBSERVED"):
            with self.subTest(status=status):
                state = self.root / ("publication-" + status)
                admission = Admission(self.repo, tree_provider=self.supplied(status))
                attempt = AdmissionAttempt(state, 1, self.head, self.base, publish=self.repo.publish_attempt)

                def read():
                    try:
                        return admission(self.head, self.base), None, 0.0
                    except ReadFailed as error:
                        return None, error, 0.0

                value, failure, _ = attempt.run(read)
                retained = json.loads(attempt.path.read_text())
                publication = retained["publication"]
                published = json.loads(git(self.work, "show", publication["commit"] + ":attempt.json"))
                if status == "UNOBSERVED":
                    self.assertIsInstance(failure, ReadFailed)
                    self.assertEqual(published["read_failure"]["read_basis"]["merge"], self.receipt(status))
                    self.assertIsNone(published["result"])
                else:
                    self.assertIsNone(failure)
                    self.assertEqual(published["result"], value)
                    self.assertEqual(published["result"]["merge"], self.receipt(status))
                self.assertNotIn("publication", published)
                self.assertEqual(native_heads(state, [{"number": 1, "headRefOid": self.head}]),
                                 {1: self.head})
                self.assertEqual(native_heads(state, [{"number": 1, "headRefOid": self.base}]), {})

    def test_pushed_native_preparation_keeps_custody_after_missing_merge_response(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        origin = self.root / "origin.git"
        git(self.root, "clone", "-q", "--bare", "--local", str(self.work), str(origin))
        git(self.work, "remote", "add", "origin", str(origin))
        hub = LocalHub(origin)
        hub.open_pr("topic", "main", "native preparation", number=1)
        def merge_unavailable(number, head):
            raise ReadFailed("MERGE_RESPONSE_UNOBSERVED")
        hub.merge = merge_unavailable
        gate = SimpleNamespace(run=lambda base, head, label: {"green": True, "tree": self.repo.tree(head)})
        receipts = self.root / "receipts"
        owner = Train(self.repo, hub, gate, receipts=receipts, tree_provider=self.supplied(),
                      max_rounds=1, comment=False, pr_comments=False, status_checks=False,
                      poll_seconds=0, poll_tries=1)
        original_push = self.repo.push_branch
        before_push = []
        def push(commit, branch):
            retained = json.loads(owner.path.read_text())["prs"]["1"]["prepared"]
            self.assertEqual((retained["commit"], retained["tree"]), (commit, self.tree))
            self.assertEqual(retained["merge"], self.receipt())
            before_push.append(retained)
            original_push(commit, branch)
        self.repo.push_branch = push
        first = owner.run([1])
        pushed = git(origin, "rev-parse", "refs/heads/topic")
        self.assertNotEqual(pushed, self.head)
        self.assertEqual(self.repo.parents(pushed), [self.head, self.base])
        self.assertEqual(first["merges"], [])
        self.assertEqual(len(before_push), 1)
        rows = hub.snapshot()
        state = self.root / "state"
        self.assertEqual(native_heads(state, rows, receipts=receipts), {1: pushed})
        restarted = Train(self.repo, hub, gate, receipts=receipts, comment=False,
                          pr_comments=False, status_checks=False)
        restarted.snapshot([1], rows)
        self.assertEqual(restarted.rows[1]["native_tree_head"], pushed)
        # A subsequent snapshot retains the same prepared occurrence on its new head.
        restarted.snapshot([1], rows)
        self.assertEqual(restarted.rows[1]["native_tree_head"], pushed)
        git(self.work, "checkout", "-q", "main")
        self.path.write_text("def f(): return 3\ndef g(): return 0\n")
        git(self.work, "commit", "-qam", "next base change")
        advanced = git(self.work, "rev-parse", "HEAD")
        git(self.work, "push", "-q", "origin", "main")
        self.repo.merge_preview = self.no_text
        self.repo.union_step = self.no_text
        tree = self.tree
        class Legacy:
            def observe(self, *args, **kwargs):
                return {"status": "LEGACY", "tree": tree, "conflicts": []}
        for provider, reason in ((None, "PROVIDER_NOT_CONFIGURED"), (Legacy(), "PROVIDER_OBSERVATION_REQUIRED")):
            row = {**rows[0], "native_tree_head": pushed}
            daemon = Daemon(self.repo, hub, gate, Admission(self.repo, tree_provider=provider),
                            state_dir=state, receipts=receipts)
            value, failure = daemon._read_admission(row, advanced)
            self.assertIsNone(value)
            self.assertIsInstance(failure, ReadFailed)
            self.assertIn(reason, failure.reason)
            self.assertEqual(failure.read_basis["merge"]["head"], pushed)
            self.assertEqual(failure.read_basis["merge"]["base"], advanced)
        self.assertEqual(native_heads(state, [{"number": 1, "headRefOid": advanced}], receipts=receipts), {})
        original_receipt = json.loads(owner.path.read_text())
        isolated = self.root / "isolated-receipts"
        isolated.mkdir()
        for coordinate, wrong in (("tree", self.repo.tree(self.head)), ("head", self.common), ("base", advanced)):
            foreign = json.loads(json.dumps(original_receipt))
            foreign["prs"]["1"]["prepared"][coordinate] = wrong
            (isolated / "train-foreign.json").write_text(json.dumps(foreign))
            self.assertEqual(native_heads(state, rows, receipts=isolated), {})

    def test_native_landing_keeps_original_commit_field_and_complete_receipt(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        origin = self.root / "origin.git"
        git(self.root, "clone", "-q", "--bare", "--local", str(self.work), str(origin))
        git(self.work, "remote", "add", "origin", str(origin))
        hub = LocalHub(origin)
        hub.open_pr("topic", "main", "native receipt", number=1)
        gate = SimpleNamespace(run=lambda base, head, label: {"green": True, "tree": self.repo.tree(head)})
        self.repo.union_step = self.no_text
        received = []

        def decision(source):
            raw = Path(source["receipt"]["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), source["receipt"]["sha256"])
            projected = json.loads(raw)
            whole = Path(projected["projection_of"]["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(whole).hexdigest(), projected["projection_of"]["sha256"])
            saved = json.loads(whole)
            self.assertEqual(saved["prs"]["1"]["merge"], self.receipt())
            self.assertEqual(saved["prs"]["1"]["native_tree_head"], self.head)
            self.assertEqual(saved["families"][0]["steps"][0]["merge"], self.receipt())
            self.assertEqual(projected["gates"][source["gate_index"]], source["gate"])
            self.assertEqual(projected["prs"], {"1": {"head_sha": self.head}})
            received.append(source)
            return {"status": "OBSERVED", "action": "act_land", "source": source,
                    "meton": {"task": "original-receipt-control", "observation": "sha256:" + "a" * 64}}

        receipts = self.root / "receipts"
        owner = Train(self.repo, hub, gate, receipts=receipts, tree_provider=self.supplied(),
                      landing_decision=decision, max_rounds=1, comment=False, pr_comments=False,
                      status_checks=False, poll_seconds=0, poll_tries=1)
        result = owner.run([1])
        self.assertEqual(len(received), 1, result.get("retry_later"))
        self.assertEqual(len(result["merges"]), 1, result.get("retry_later"))
        landed = result["merges"][0]
        # Original test_train passes this field to the commit's parent reader.
        self.assertIsInstance(landed["merge"], str)
        self.assertEqual(landed["merge"], git(origin, "rev-parse", "refs/heads/main"))
        self.assertEqual(len(self.repo.parents(landed["merge"])), 2)
        self.assertEqual(landed["merge_observation"], self.receipt())
        self.assertEqual(landed["observed_tree"], self.tree)
        self.assertTrue(landed["identity"])
        saved = json.loads(owner.path.read_text())
        self.assertEqual(saved["merges"][0], landed)
        self.assertEqual(saved["prs"]["1"]["prepared"]["merge"], self.receipt())
        pushed = git(origin, "rev-parse", "refs/heads/topic")
        self.assertEqual(native_heads(self.root / "state", [{"number": 1, "headRefOid": pushed}],
                                      receipts=receipts), {1: pushed})

    def replay_source(self, command=""):
        state = self.root / "replay-state"
        value = Admission(self.repo, tree_provider=self.supplied())(self.head, self.base)
        attempt = AdmissionAttempt(state, 1, self.head, self.base)
        attempt.update(result=value, finished_at=1, terminal_at=1)
        merged = git(self.work, "commit-tree", self.tree, "-p", self.base, "-p", self.head,
                     "-m", "recorded native merge")
        found = [replay.Reconstructed(1, self.base, self.head, merged)]
        config = from_dict({"repo": "replay/local", "clone": str(self.work), "state_dir": str(state),
            "gate": {"commands": ["true"]}, "train": {"family_size": 8, "jobs": 1, "rate_floor": 0},
            "merge": {"tree_command": command, "tree_timeout_seconds": 30}})
        return config, found

    def test_replay_receives_the_configured_reader_and_exact_original_returns(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        config, found = self.replay_source("configured original reader")
        for status in ("CLEAN", "CONFLICT", "UNOBSERVED"):
            with patch.object(replay, "TreeCommand", return_value=self.supplied(status)) as factory:
                with patch.object(RealGit, "merge_preview", side_effect=self.no_text), \
                        patch.object(RealGit, "union_step", side_effect=self.no_text):
                    result = replay.run(config, found)
            command, directory = factory.call_args.args
            self.assertEqual(command, config.merge.tree_command)
            self.assertNotEqual(directory, config.clone)
            self.assertEqual(factory.call_args.kwargs, {"timeout": 30})
            received = result["admission"][1]
            if status == "CLEAN":
                self.assertEqual(received["decision"], "ADMIT")
                self.assertEqual(received["merge"], self.receipt())
                self.assertEqual(result["families"][0]["tree"], self.tree)
                self.assertTrue(result["families"][0]["steps"][0]["native_tree_required"])
            elif status == "CONFLICT":
                self.assertEqual(received["decision"], "HOLD")
                self.assertEqual(received["merge"], self.receipt("CONFLICT"))
                self.assertEqual(result["families"], [])
            else:
                self.assertEqual(received["decision"], "RETRY")
                self.assertEqual(received["read_basis"]["merge"], self.receipt("UNOBSERVED"))
                self.assertEqual(result["families"], [])
        self.assertEqual(self.snapshot(), self.before)

    def test_replay_cannot_drop_a_recorded_native_head_when_its_provider_is_lost(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        config, found = self.replay_source()
        with patch.object(RealGit, "merge_preview", side_effect=self.no_text):
            absent = replay.run(config, found)
            tree = self.tree
            class Legacy:
                def observe(self, *args, **kwargs):
                    return {"status": "LEGACY", "tree": tree, "conflicts": []}
            config.merge.tree_command = "configured original reader"
            with patch.object(replay, "TreeCommand", return_value=Legacy()):
                legacy = replay.run(config, found)
        for result, reason in ((absent, "PROVIDER_NOT_CONFIGURED"), (legacy, "PROVIDER_OBSERVATION_REQUIRED")):
            received = result["admission"][1]
            self.assertEqual(received["decision"], "RETRY")
            self.assertIn(reason, received["reason"])
            self.assertEqual(received["read_basis"]["head"], self.head)
            self.assertEqual(received["read_basis"]["base"], self.base)
            self.assertEqual(received["read_basis"]["merge"]["status"], "UNOBSERVED")
        self.assertEqual(self.snapshot(), self.before)

    def test_first_unavailable_native_read_keeps_its_requirement_through_restart(self):
        os.environ.pop("METON_MERGE_PROJECT", None)
        self.repo.merge_preview = self.no_text
        state = self.root / "state"
        row = {"number": 1, "headRefOid": self.head}
        owner = Daemon(self.repo, object(), object(), Admission(self.repo, tree_provider=self.supplied("UNOBSERVED")),
                       state_dir=state, receipts=self.root / "receipts")
        attempt = AdmissionAttempt(state, 1, self.head, self.base)
        def original_read():
            started = time.monotonic()
            value, failure = owner._read_admission(row, self.base)
            return value, failure, time.monotonic() - started
        value, failure, _ = attempt.run(original_read)
        self.assertIsNone(value)
        self.assertIsInstance(failure, ReadFailed)
        retained_attempt = attempt.snapshot()
        self.assertEqual(retained_attempt["read_failure"]["read_basis"]["merge"], self.receipt("UNOBSERVED"))
        self.assertEqual(native_heads(state, [row]), {1: self.head})
        resumed = {**row, "native_tree_head": self.head}
        tree = self.tree
        class Legacy:
            def observe(self, *args, **kwargs):
                return {"status": "LEGACY", "tree": tree, "conflicts": []}
        for provider, reason in ((None, "PROVIDER_NOT_CONFIGURED"), (Legacy(), "PROVIDER_OBSERVATION_REQUIRED")):
            restarted = Daemon(self.repo, object(), object(), Admission(self.repo, tree_provider=provider),
                               state_dir=state, receipts=self.root / "receipts")
            value, failure = restarted._read_admission(resumed, self.base)
            self.assertIsNone(value)
            self.assertIsInstance(failure, ReadFailed)
            self.assertIn(reason, failure.reason)
            self.assertEqual(failure.read_basis["merge"]["head"], self.head)
            self.assertEqual(failure.read_basis["merge"]["base"], self.base)
        self.assertEqual(native_heads(state, [{"number": 1, "headRefOid": self.common}]), {})
        for part, key in (("read_basis", "base"), ("merge", "head")):
            foreign = json.loads(json.dumps(retained_attempt))
            basis = foreign["read_failure"]["read_basis"]
            (basis if part == "read_basis" else basis["merge"])[key] = self.common
            self.assertEqual(native_heads(self.root / "absent", [row], [foreign]), {})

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


class RepairReceiptBoundary(unittest.TestCase):
    """Original repair consumers receive decoded fixtures and write real Git objects."""

    setUp = NativeMergeRead.setUp
    snapshot = NativeMergeRead.snapshot
    no_text = NativeMergeRead.no_text
    receipt = ReceiptBoundary.receipt
    receive = ReceiptBoundary.receive
    supplied = ReceiptBoundary.supplied

    def owner(self, status="CLEAN"):
        self.effects = []
        self.repo.main_sha = lambda: self.base
        self.repo.union_step = self.no_text
        self.repo.repair_step = self.no_text
        self.repo.merge_preview = self.no_text
        self.repo.push_branch = lambda commit, ref: self.effects.append(("push", commit, ref))
        gh = SimpleNamespace(pull=lambda number: {"state": "open", "head_sha": self.base},
            open_pr=lambda *args: self.effects.append(("open", *args)) or 2,
            comment=lambda *args: self.effects.append(("comment", *args)),
            close=lambda *args: self.effects.append(("close", *args)))
        provider = self.supplied(status)
        owner = Daemon(self.repo, gh, object(), Admission(self.repo, tree_provider=provider),
            state_dir=self.root / "state", receipts=self.root / "receipts",
            train_options={"tree_provider": provider, "pr_comments": False, "status_checks": False})
        row = {"number": 1, "headRefOid": self.head, "headRefName": "topic", "title": "one change",
               "native_tree_head": self.head}
        summary = {"at": "original-observation", "held": [], "held_rows": [], "retry_later": [],
                   "reasons": {}, "repaired": [], "restacked": [], "relanded": []}
        return owner, row, owner.load_state(), summary

    def test_repair_pushes_the_observed_tree_and_original_pair_of_parents(self):
        owner, row, state, summary = self.owner()
        owner.repair(row, "STALE_BASE", ["github:NOT_MERGEABLE"], state, summary)
        self.assertEqual(len(self.effects), 1)
        effect, commit, ref = self.effects[0]
        self.assertEqual((effect, ref), ("push", "topic"))
        self.assertEqual(self.repo.tree(commit), self.tree)
        self.assertEqual(self.repo.parents(commit), [self.head, self.base])
        self.assertEqual(summary["repair_merges"][0]["merge"], self.receipt())
        self.assertEqual(self.snapshot(), self.before)

    def record_tick(self, owner, summary):
        summary.update({"admission_seconds": {}, "admitted": [], "merged": [], "inflight": [], "receipts": []})
        owner._write_tick_receipt(summary)

    def test_repaired_head_keeps_native_custody_after_the_provider_disappears(self):
        owner, row, state, summary = self.owner()
        owner.repair(row, "STALE_BASE", [], state, summary)
        final = self.effects[0][1]
        self.record_tick(owner, summary)
        returned = {"number": 1, "headRefOid": final}
        retained = native_heads(owner.state_dir, [returned], receipts=owner.receipts)
        self.assertEqual(retained, {1: final})
        returned["native_tree_head"] = retained[1]
        restarted = Daemon(self.repo, object(), object(), Admission(self.repo),
                          state_dir=owner.state_dir, receipts=owner.receipts)
        value, failure = restarted._read_admission(returned, self.base)
        self.assertIsNone(value)
        self.assertIsInstance(failure, ReadFailed)
        self.assertIn("PROVIDER_NOT_CONFIGURED", failure.reason)
        self.assertEqual(native_heads(owner.state_dir, [{"number": 1, "headRefOid": self.common}],
                                      receipts=owner.receipts), {})

    def test_reland_and_restack_keep_the_observed_tree_and_successor_requirement(self):
        self.no_merge_tree()
        case = self
        calls = []
        class OriginalReturns:
            def observe(self, ours, theirs, **options):
                calls.append((ours, theirs, options))
                value = {**case.receipt(), "head": ours, "base": theirs,
                         "lane_order": [ours, theirs], "ancestor_override": options.get("ancestor_override")}
                return TreeCommand("unused", case.work)._receive(ours, theirs, 0, json.dumps(value), "",
                    ancestor_override=options.get("ancestor_override"))
        for operation, failed_comment in (("reland", False), ("restack", False),
                                          ("reland", True), ("restack", True)):
            with self.subTest(operation=operation, failed_comment=failed_comment):
                calls.clear()
                owner, row, state, summary = self.owner()
                supplied = OriginalReturns()
                owner.train_options["tree_provider"] = supplied
                owner.admission = Admission(self.repo, tree_provider=supplied)
                if failed_comment:
                    def rejected_comment(*arguments):
                        self.effects.append(("comment", *arguments))
                        raise ReadFailed("GITHUB_POST_UNOBSERVED")
                    owner.gh.comment = rejected_comment
                if operation == "reland":
                    owner.reland(row, "UNORDERED", state, summary)
                else:
                    owner.restack(row, {"new_number": 3, "ref": "ordered", "head": self.common}, state, summary)
                self.assertEqual([effect[0] for effect in self.effects],
                                 ["push", "open", "comment"] if failed_comment else ["push", "open", "comment", "close"])
                if failed_comment:
                    self.assertEqual(summary["retry_later"], [1])
                final = self.effects[0][1]
                self.assertEqual(self.repo.tree(final), self.tree)
                self.assertEqual(self.repo.parents(final), [self.base])
                self.assertEqual(calls[0][:2], (self.head, self.base))
                self.assertTrue(all(read[2]["required"] for read in calls))
                if operation == "restack":
                    self.assertEqual(calls[1][:2], (self.base, self.head))
                    self.assertEqual(calls[1][2]["ancestor_override"], self.common)
                self.record_tick(owner, summary)
                self.assertEqual(native_heads(owner.state_dir, [{"number": 2, "headRefOid": final}],
                                              receipts=owner.receipts), {2: final})
        self.assertEqual(self.snapshot(), self.before)

    def test_every_repair_route_retains_native_conflict_or_missing_read_before_any_effect(self):
        for status in ("CONFLICT", "UNOBSERVED"):
            for operation in ("repair", "reland", "restack"):
                with self.subTest(status=status, operation=operation):
                    owner, row, state, summary = self.owner(status)
                    if operation == "repair":
                        owner.repair(row, "STALE_BASE", [], state, summary)
                    elif operation == "reland":
                        owner.reland(row, "UNORDERED", state, summary)
                    else:
                        owner.restack(row, {"new_number": 2, "ref": "ordered", "head": self.common}, state, summary)
                    self.assertEqual(self.effects, [])
                    self.assertEqual(summary["repair_merges"][0]["merge"], self.receipt(status))
                    if status == "CONFLICT":
                        self.assertEqual(summary["held"], [1])
                        self.assertEqual(state["held"]["1"]["merge"], self.receipt(status))
                        self.assertEqual(state["held"]["1"]["paths"], ["example.py"])
                    else:
                        self.assertEqual(summary["held"], [])
                        self.assertEqual(summary["retry_later"], [1])
                        self.assertIn("READER_SOURCE_UNOBSERVED", summary["reasons"]["1"])
        self.assertEqual(self.snapshot(), self.before)

    def replay_provider(self, status="CLEAN"):
        case = self
        class OriginalReturn:
            def observe(self, ours, theirs, **options):
                case.assertEqual((ours, theirs, options["ancestor_override"]),
                                 (case.base, case.head, case.common))
                case.assertTrue(options["required"])
                value = {**case.receipt(status), "head": ours, "base": theirs,
                         "lane_order": [ours, theirs], "ancestor_override": case.common}
                return TreeCommand("unused", case.work)._receive(ours, theirs,
                    {"CLEAN": 0, "CONFLICT": 1, "UNOBSERVED": 126}[status], json.dumps(value), "",
                    ancestor_override=case.common)
        return OriginalReturn()

    def no_merge_tree(self):
        original = self.repo._run
        def read(*args, **kwargs):
            self.assertNotIn("merge-tree", args, "replay reacquired the textual donor")
            return original(*args, **kwargs)
        self.repo._run = read

    def test_restack_receives_original_parent_and_preserves_author_message_and_linear_history(self):
        self.no_merge_tree()
        result = self.repo.restack(self.common, self.head, self.base,
                                  tree_provider=self.replay_provider(), native_required=True)
        self.assertEqual(result.status, "CLEAN")
        self.assertEqual(result.tree, self.tree)
        self.assertEqual(len(result.commits), 1)
        self.assertEqual(self.repo.parents(result.commits[0]), [self.base])
        fields = "--format=%an%x00%ae%x00%aI%x00%B"
        self.assertEqual(git(self.work, "log", "-1", fields, result.commits[0]),
                         git(self.work, "log", "-1", fields, self.head))
        self.assertEqual(result.observations[0]["merge"]["ancestor_override"], self.common)
        self.assertEqual(self.snapshot(), self.before)

    def test_restack_keeps_exact_native_refusal_and_does_not_reacquire_text(self):
        self.no_merge_tree()
        for status, expected in (("CONFLICT", "CONFLICT"), ("UNOBSERVED", "FAILED")):
            with self.subTest(status=status):
                result = self.repo.restack(self.common, self.head, self.base,
                    tree_provider=self.replay_provider(status), native_required=True)
                self.assertEqual(result.status, expected)
                self.assertEqual(result.commits, [])
                self.assertEqual(result.observations[0]["merge"]["witness"], self.receipt(status)["witness"])
                self.assertEqual(result.observations[0]["merge"]["ancestor_override"], self.common)
        missing = self.repo.restack(self.common, self.head, self.base, native_required=True)
        self.assertEqual(missing.status, "FAILED")
        self.assertIn("PROVIDER_NOT_CONFIGURED", missing.reason)
        class Legacy:
            def observe(inner, *args, **kwargs):
                return {"status": "LEGACY", "tree": self.tree, "conflicts": []}
        lost = self.repo.restack(self.common, self.head, self.base, tree_provider=Legacy(), native_required=True)
        self.assertEqual(lost.status, "FAILED")
        self.assertIn("PROVIDER_OBSERVATION_REQUIRED", lost.reason)
        self.assertEqual(self.snapshot(), self.before)

    def test_replay_override_cannot_be_lost_or_rebound_at_the_receiver(self):
        original = {**self.receipt(), "ancestor_override": self.common}
        receiver = TreeCommand("unused", self.work)
        for value in ({**original, "ancestor_override": None},
                      {**original, "ancestor_override": self.base}):
            read = receiver._receive(self.head, self.base, 0, json.dumps(value), "",
                                     ancestor_override=self.common)
            self.assertEqual(read["status"], "UNOBSERVED")
            self.assertEqual(read["provider_return"], value)
        for ancestor in ("foreign", self.tree, "f" * 40):
            read = receiver.observe(self.head, self.base, required=True, ancestor_override=ancestor)
            self.assertEqual(read["status"], "UNOBSERVED")
            self.assertEqual(read["read_failure"], "MERGE_ANCESTOR_UNREAD")


if __name__ == "__main__":
    unittest.main()
