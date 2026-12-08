"""An enrolled merge step cannot proceed without its native provider's return."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from fakes import Admission, Clock, DaemonGitHub, DaemonRepo, FakeGate, FakeGitHub, FakeRepo, git
from svrf.daemon import Daemon
from svrf.git import RealGit
from svrf.train import Train
from svrf.tree_provider import TreeCommand
from test_tree_provider import FakeProvider, train


class NativeProvider(FakeProvider):
    """Bound receiver fixtures; original Git/JSON controls live in test_native_admission_tree."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requirements = []
        self.prepared_commits = []

    def propose(self, ours, theirs, *, required=False, prepared_commit=None):
        self.requirements.append(required)
        self.prepared_commits.append(prepared_commit)
        return super().propose(ours, theirs)

    def observe(self, ours, theirs, *, required=False, prepared_commit=None):
        tree, reason = self.propose(ours, theirs, required=required, prepared_commit=prepared_commit)
        value = {"head": ours, "base": theirs, "ancestor_override": None,
                 "lane_order": [ours, theirs], "conflicts": []}
        if reason is not None or self.mode == "wrong":
            return {**value, "status": "UNOBSERVED", "tree": None,
                    "read_failure": reason or "PROVIDER_TREE_UNOBSERVED", "proposed_tree": tree}
        return {**value, "status": "CLEAN", "tree": tree}


class NativeTreeRequired(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.environment = patch.dict(os.environ, {"METON_MERGE_PROJECT": str(self.project)})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def enroll(self, head="h11"):
        address = self.project / "lines" / "merge-tree" / head / "DECISION.json"
        address.parent.mkdir(parents=True, exist_ok=True)
        address.write_text('{"task":"the-native-task","record":"the-native-record"}\n')
        return address

    def run_train(self, *, mode="same", provider=True, legacy=False):
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        supplied = (FakeProvider if legacy else NativeProvider)(repo, mode) if provider else None
        owner = train(repo, gh, gate, self.root / "receipts", tree_provider=supplied, max_rounds=1)
        result = owner.run([11])
        return repo, gh, gate, supplied, result

    def assert_unpublished(self, repo, gh, gate, receipt):
        self.assertEqual(gh.merged, [])
        self.assertEqual(repo.pushes, [])
        self.assertEqual(gate.trees, [])
        self.assertEqual(receipt["holds"], [])
        self.assertTrue(receipt["retry_later"])
        self.assertIn("NATIVE_MERGE_TREE_UNOBSERVED", receipt["retry_later"][0]["reason"])

    def test_an_enrolled_head_with_no_provider_cannot_plan_or_land(self):
        self.enroll()
        repo, gh, gate, _, receipt = self.run_train(provider=False)
        self.assert_unpublished(repo, gh, gate, receipt)

    def test_an_empty_enrollment_directory_requires_the_native_provider(self):
        enrollment = self.project / "lines" / "merge-tree" / "h11"
        enrollment.mkdir(parents=True)
        for mode in ("absent", "refuse", "fail", "wrong"):
            with self.subTest(mode=mode):
                repo, gh, gate, provider, receipt = self.run_train(mode=mode, provider=mode != "absent")
                self.assert_unpublished(repo, gh, gate, receipt)
                if provider is not None:
                    self.assertEqual(provider.requirements, [True])

    def test_a_tuple_address_alone_requires_the_native_provider(self):
        enrollment = self.project / "lines" / "merge-tree" / "h11"
        address = enrollment / "c0" / "h11" / "c0" / "DECISION.json"
        address.parent.mkdir(parents=True)
        address.write_text('{"task":"the-native-task","record":"the-native-record"}\n')
        self.assertFalse((enrollment / "DECISION.json").exists())
        for mode in ("absent", "refuse", "fail", "wrong"):
            with self.subTest(mode=mode):
                repo, gh, gate, provider, receipt = self.run_train(mode=mode, provider=mode != "absent")
                self.assert_unpublished(repo, gh, gate, receipt)
                if provider is not None:
                    self.assertEqual(provider.requirements, [True])
        _, gh, _, provider, receipt = self.run_train()
        self.assertEqual(gh.merged, [11])
        self.assertEqual(provider.requirements, [True, True])
        self.assertEqual(receipt["tree_provider"]["git"], 0)

    def test_refusal_crash_and_wrong_tree_cannot_fall_back_for_an_enrolled_head(self):
        self.enroll()
        for mode in ("refuse", "fail", "wrong"):
            with self.subTest(mode=mode):
                repo, gh, gate, provider, receipt = self.run_train(mode=mode)
                self.assert_unpublished(repo, gh, gate, receipt)
                self.assertTrue(provider.calls)

    def test_a_required_observed_tree_never_runs_the_textual_git_step(self):
        self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        provider = NativeProvider(repo)
        owner = train(repo, gh, gate, self.root / "receipts", tree_provider=provider, max_rounds=1)
        with patch.object(repo, "union_step", side_effect=AssertionError("textual donor was reacquired")) as independent:
            receipt = owner.run([11])
        self.assertEqual(gh.merged, [11])
        independent.assert_not_called()
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(provider.requirements, [True, True])
        self.assertTrue(all(row["identity"] for row in receipt["merges"]))
        self.assertEqual(receipt["tree_provider"]["git"], 0)

    def test_required_provider_only_receives_an_already_existing_prepared_commit(self):
        self.enroll()
        repo = FakeRepo([11, 12])
        provider = NativeProvider(repo)
        owner = train(repo, FakeGitHub(repo), FakeGate(repo), self.root / "receipts",
                      tree_provider=provider, max_rounds=1)
        with patch.object(repo, "union_step", side_effect=AssertionError("textual donor was reacquired")):
            joined, _ = owner.merge_step("h12", "h11", "concurrent", native_required=True)
            forward, _ = owner.merge_step("c0", "h11", "forward", native_required=True)
        self.assertEqual((joined.status, forward.status), ("CLEAN", "CLEAN"))
        self.assertEqual(repo.parents(joined.commit), ["h11", "h12"])
        self.assertEqual(forward.commit, "h11")
        self.assertEqual(provider.prepared_commits, [None, "h11"])

    def test_a_native_refusal_at_landing_cannot_reuse_the_planning_return(self):
        self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        provider = NativeProvider(repo)
        propose = provider.propose
        observed = []

        def read(ours, theirs, *, required=False, prepared_commit=None):
            observed.append((ours, theirs))
            if len(observed) == 1:
                return propose(ours, theirs, required=required, prepared_commit=prepared_commit)
            return None, "PROVIDER_EXIT:126:NATIVE_RECORD_CHANGED"

        provider.propose = read
        owner = train(repo, gh, gate, self.root / "receipts", tree_provider=provider, max_rounds=1)
        receipt = owner.run([11])
        self.assertEqual(gh.merged, [])
        self.assertEqual(repo.pushes, [])
        self.assertEqual(len(gate.trees), 1)
        self.assertEqual(len(observed), 2)
        self.assertTrue(any(row["alert"] == "PREPARE_DIVERGED" for row in receipt["alerts"]))

    def test_an_enrollment_removed_after_planning_still_requires_the_landing_read(self):
        address = self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        provider = NativeProvider(repo)
        propose = provider.propose
        requirements = []

        def read(ours, theirs, *, required=False, prepared_commit=None):
            requirements.append(required)
            if len(requirements) == 1:
                shutil.rmtree(address.parent)
                return propose(ours, theirs, required=required, prepared_commit=prepared_commit)
            if required:
                return None, "PROVIDER_EXIT:126:NATIVE_MERGE_DOCUMENT_UNOBSERVED"
            return propose(ours, theirs)

        provider.propose = read
        receipt = train(repo, gh, gate, self.root / "receipts",
                        tree_provider=provider, max_rounds=1).run([11])
        self.assertEqual(requirements, [True, True])
        self.assertEqual((gh.merged, repo.pushes), ([], []))
        self.assertEqual(len(gate.trees), 1)
        self.assertTrue(any(row["alert"] == "PREPARE_DIVERGED" for row in receipt["alerts"]))

    def test_enrollment_removal_cannot_restore_fallback_in_the_next_round(self):
        address = self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        provider = NativeProvider(repo)
        original = provider.propose
        requirements = []

        def read(ours, theirs, *, required=False, prepared_commit=None):
            requirements.append(required)
            if len(requirements) == 1:
                shutil.rmtree(address.parent)
                return original(ours, theirs, required=required, prepared_commit=prepared_commit)
            return None, "PROVIDER_EXIT:126:NATIVE_MERGE_DOCUMENT_UNOBSERVED"

        provider.propose = read
        receipt = train(repo, gh, gate, self.root / "receipts",
                        tree_provider=provider, max_rounds=2).run([11])
        self.assertEqual((gh.merged, repo.pushes), ([], []))
        self.assertGreaterEqual(len(requirements), 3)
        self.assertTrue(all(requirements), requirements)
        self.assertEqual(receipt["prs"]["11"]["native_tree_head"], "h11")
        self.assertEqual(receipt["tree_provider"]["git"], 0)

    def test_bisection_replanning_keeps_the_original_head_requirement(self):
        address = self.enroll()
        repo = FakeRepo([11, 12])
        gh, gate = FakeGitHub(repo), FakeGate(repo, bad={12})
        provider = NativeProvider(repo)
        original = provider.propose
        requirements = []

        def read(ours, theirs, *, required=False, prepared_commit=None):
            if ours == "h11":
                requirements.append(required)
                if len(requirements) == 1:
                    shutil.rmtree(address.parent)
                else:
                    return None, "PROVIDER_EXIT:126:NATIVE_MERGE_DOCUMENT_UNOBSERVED"
            return original(ours, theirs, required=required, prepared_commit=prepared_commit)

        provider.propose = read
        receipt = train(repo, gh, gate, self.root / "receipts",
                        tree_provider=provider, max_rounds=1).run([11, 12])
        self.assertEqual((gh.merged, repo.pushes), ([], []))
        self.assertGreaterEqual(len(requirements), 2)
        self.assertTrue(all(requirements), requirements)
        self.assertTrue(receipt["splits"], "the original red family was not bisected")
        self.assertEqual(receipt["prs"]["11"]["native_tree_head"], "h11")

    def test_a_changed_head_cannot_borrow_the_previous_heads_requirement(self):
        address = self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        provider = NativeProvider(repo)
        owner = train(repo, gh, gate, self.root / "receipts", tree_provider=provider)
        owner.snapshot([11])
        original = owner.plan([11], repo.main)
        self.assertTrue(original["steps"][0]["native_tree_required"])
        shutil.rmtree(address.parent)
        changed = repo._new({0, 11, 99}, ("h11",))
        repo.heads[11] = repo.branches["pr-11"] = changed
        provider.mode = "refuse"
        owner.snapshot([11])
        family = owner.plan([11], repo.main)
        self.assertIsNone(family)
        self.assertEqual(provider.requirements, [True, False])
        self.assertEqual(owner.receipt["prs"]["11"]["native_tree_head"], changed)
        self.assertEqual(owner.receipt["prs"]["11"]["merge"]["head"], changed)

    def _restart_after_native_enrollment_removal(self, *, disable=False):
        address = self.enroll()
        repo = DaemonRepo([11])
        gh, clock = DaemonGitHub(repo), Clock()
        provider = NativeProvider(repo)
        original = provider.propose
        requirements = []

        def read(ours, theirs, *, required=False, prepared_commit=None):
            requirements.append(required)
            if len(requirements) == 1:
                shutil.rmtree(address.parent)
                return original(ours, theirs, required=required, prepared_commit=prepared_commit)
            return None, "PROVIDER_EXIT:126:NATIVE_MERGE_DOCUMENT_UNOBSERVED"

        provider.propose = read

        def owner():
            return Daemon(repo, gh, FakeGate(repo), Admission(), state_dir=self.root / "state",
                          receipts=self.root / "receipts", clock=clock, sleep=clock.sleep,
                          train_options={"poll_seconds": 0, "max_rounds": 1, "tree_provider": provider})

        daemon = owner()
        first = daemon.tick()
        daemon.close()
        self.assertEqual(first["merged"], [])
        if disable:
            os.environ.pop("METON_MERGE_PROJECT")
        restarted = owner()
        self.addCleanup(restarted.close)
        second = restarted.tick()
        return repo, gh, requirements, second

    def test_a_restarted_daemon_receives_the_exact_head_requirement_from_its_receipt(self):
        repo, gh, requirements, summary = self._restart_after_native_enrollment_removal()
        self.assertEqual((gh.merged, repo.pushes), ([], []))
        self.assertGreaterEqual(len(requirements), 3)
        self.assertTrue(all(requirements), requirements)
        self.assertEqual(summary["merged"], [])
        self.assertIn(11, summary["retry_later"])

    def test_disabling_the_native_project_keeps_the_observed_requirement_after_restart(self):
        repo, gh, requirements, summary = self._restart_after_native_enrollment_removal(disable=True)
        self.assertEqual((gh.merged, repo.pushes), ([], []))
        self.assertGreaterEqual(len(requirements), 3)
        self.assertTrue(all(requirements), requirements)
        self.assertEqual(summary["merged"], [])
        self.assertIn(11, summary["retry_later"])

    def test_a_changed_task_borrowed_record_or_file_input_refusal_cannot_land(self):
        self.enroll()
        for refusal in ("TASK_CHANGED", "BORROWED_RECORD", "FILE_BOUND_INPUT"):
            with self.subTest(refusal=refusal):
                repo = FakeRepo([11])
                gh, gate = FakeGitHub(repo), FakeGate(repo)
                provider = NativeProvider(repo)
                provider.propose = lambda *_, **__: (None, "PROVIDER_EXIT:126:" + refusal)
                receipt = train(repo, gh, gate, self.root / "receipts",
                                tree_provider=provider, max_rounds=1).run([11])
                self.assert_unpublished(repo, gh, gate, receipt)
                self.assertIn(refusal, receipt["retry_later"][0]["reason"])

    def test_a_malformed_or_nonregular_address_does_not_restore_fallback(self):
        for kind in ("malformed", "directory", "dangling-link"):
            with self.subTest(kind=kind):
                address = self.enroll()
                address.unlink()
                if kind == "malformed":
                    address.write_text("not a native decision\n")
                elif kind == "directory":
                    address.mkdir()
                else:
                    address.symlink_to("absent")
                try:
                    repo, gh, gate, _, receipt = self.run_train(mode="refuse")
                    self.assert_unpublished(repo, gh, gate, receipt)
                finally:
                    address.rmdir() if kind == "directory" else address.unlink()

    def test_an_unread_enrollment_is_not_an_absent_enrollment(self):
        address = self.enroll()
        original = Path.lstat

        def lstat(path, *args, **kwargs):
            if path == address.parent:
                raise PermissionError("enrollment is unread")
            return original(path, *args, **kwargs)

        with patch.object(Path, "lstat", lstat):
            repo, gh, gate, _, receipt = self.run_train(mode="refuse")
        self.assertEqual((gh.merged, repo.pushes, gate.trees), ([], [], []))
        self.assertIn("NATIVE_MERGE_FAMILY_UNOBSERVED", receipt["retry_later"][0]["reason"])

    def test_a_non_directory_enrollment_does_not_restore_fallback(self):
        enrollment = self.project / "lines" / "merge-tree" / "h11"
        enrollment.parent.mkdir(parents=True)
        for kind in ("file", "dangling-link"):
            with self.subTest(kind=kind):
                if kind == "file":
                    enrollment.write_text("not an enrollment directory\n")
                else:
                    enrollment.symlink_to("absent")
                try:
                    repo, gh, gate, _, receipt = self.run_train(mode="refuse")
                    self.assertEqual((gh.merged, repo.pushes, gate.trees), ([], [], []))
                    self.assertIn("NATIVE_MERGE_", receipt["retry_later"][0]["reason"])
                finally:
                    enrollment.unlink()

    def test_enrollment_removal_during_the_native_read_cannot_restore_fallback(self):
        address = self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        provider = NativeProvider(repo)
        required_reads = []
        def read(ours, theirs, *, required=False, prepared_commit=None):
            required_reads.append(required)
            shutil.rmtree(address.parent)
            return None, "PROVIDER_EXIT:126:NATIVE_MERGE_DOCUMENT_UNOBSERVED"

        provider.propose = read
        with patch.object(repo, "union_step", side_effect=AssertionError("textual donor was reacquired")):
            receipt = train(repo, gh, gate, self.root / "receipts",
                            tree_provider=provider, max_rounds=1).run([11])
        self.assert_unpublished(repo, gh, gate, receipt)
        self.assertEqual(required_reads, [True])

    def test_a_provider_that_cannot_carry_the_requirement_cannot_land(self):
        self.enroll()
        repo = FakeRepo([11])
        gh, gate = FakeGitHub(repo), FakeGate(repo)
        receipt = train(repo, gh, gate, self.root / "receipts",
                        tree_provider=FakeProvider(repo), max_rounds=1).run([11])
        self.assert_unpublished(repo, gh, gate, receipt)

    def test_the_enrollment_head_cannot_escape_its_address(self):
        repo = FakeRepo([11])
        owner = train(repo, FakeGitHub(repo), FakeGate(repo), self.root / "receipts")
        with patch.object(repo, "union_step") as merge:
            step, _ = owner.merge_step(repo.main, "../h11", "preview")
        self.assertEqual(step.status, "FAILED")
        self.assertIn("NATIVE_MERGE_FAMILY_UNOBSERVED", step.reason)
        merge.assert_not_called()

    def test_an_unenrolled_head_keeps_the_existing_fallback(self):
        repo, gh, _, _, receipt = self.run_train(mode="refuse", legacy=True)
        self.assertEqual(gh.merged, [11])
        self.assertEqual(repo.tree(repo.main), "T0,11")
        self.assertEqual(receipt["tree_provider"]["git"], 2)

    def test_the_existing_round_receipt_retains_the_unobserved_read(self):
        self.enroll()
        repo = DaemonRepo([11])
        gh, clock = DaemonGitHub(repo), Clock()
        provider = NativeProvider(repo, "refuse")
        daemon = Daemon(repo, gh, FakeGate(repo), Admission(), state_dir=self.root / "state",
                        receipts=self.root / "receipts", clock=clock, sleep=clock.sleep,
                        train_options={"poll_seconds": 0, "tree_provider": provider})
        summary = daemon.tick()
        self.assertEqual(summary["merged"], [])
        self.assertEqual(summary["tree_provider"]["git"], 0)
        self.assertEqual(summary["tree_provider"]["unobserved"], len(provider.calls))
        self.assertTrue(summary["retry_later"])

    def test_an_unset_project_keeps_the_existing_fallback(self):
        self.enroll()
        os.environ.pop("METON_MERGE_PROJECT")
        _, gh, _, _, receipt = self.run_train(mode="refuse", legacy=True)
        self.assertEqual(gh.merged, [11])
        self.assertEqual(receipt["tree_provider"]["git"], 2)


class NativeFastForward(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "project"
        self.project.mkdir()
        environment = patch.dict(os.environ, {"METON_MERGE_PROJECT": str(self.project)})
        environment.start()
        self.addCleanup(environment.stop)
        self.work = self.root / "repo"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        (self.work / "a").write_text("base\n")
        git(self.work, "add", "a")
        git(self.work, "commit", "-qm", "base")
        self.base = git(self.work, "rev-parse", "HEAD")
        (self.work / "a").write_text("head\n")
        git(self.work, "commit", "-qam", "head")
        self.head = git(self.work, "rev-parse", "HEAD")
        self.repo = RealGit(self.work)

    def enroll(self, head):
        address = self.project / "lines" / "merge-tree" / head / "DECISION.json"
        address.parent.mkdir(parents=True, exist_ok=True)
        address.write_text("{}\n")

    def test_both_fast_forward_directions_require_a_provider(self):
        for acc, head in ((self.base, self.head), (self.head, self.base)):
            with self.subTest(acc=acc, head=head):
                self.enroll(head)
                owner = Train(self.repo, object(), object(), receipts=self.root / "receipts")
                step, _ = owner.merge_step(acc, head, "preview")
                self.assertEqual(step.status, "FAILED")
                self.assertIsNone(step.commit)
                self.assertIsNone(step.tree)
                self.assertIn("NATIVE_MERGE_TREE_UNOBSERVED", step.reason)

    def test_fast_forward_agreement_is_actually_read(self):
        for acc, head in ((self.base, self.head), (self.head, self.base)):
            with self.subTest(acc=acc, head=head):
                self.enroll(head)
                provider = type("Provider", (), {})()
                calls = []

                def observe(ours, theirs, *, required=False, prepared_commit=None):
                    self.assertTrue(required)
                    self.assertEqual(prepared_commit, self.head)
                    calls.append((ours, theirs))
                    return {"status": "CLEAN", "tree": self.repo.tree(self.head), "conflicts": [],
                            "head": ours, "base": theirs, "ancestor_override": None}

                provider.observe = observe
                owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                              tree_provider=provider)
                with patch.object(self.repo, "union_step", side_effect=AssertionError("textual donor was reacquired")):
                    step, record = owner.merge_step(acc, head, "preview")
                self.assertEqual(step.status, "CLEAN")
                self.assertEqual(step.commit, self.head)
                self.assertEqual(calls, [(head, acc)])
                self.assertEqual(record["tree_source"], "provider")

    def test_fast_forward_refusal_has_no_git_fallback(self):
        for acc, head in ((self.base, self.head), (self.head, self.base)):
            with self.subTest(acc=acc, head=head):
                self.enroll(head)
                def observe(ours, theirs, **options):
                    return {"status": "UNOBSERVED", "tree": None, "conflicts": [],
                            "head": ours, "base": theirs, "ancestor_override": None,
                            "read_failure": "PROVIDER_EXIT:126"}
                provider = type("Provider", (), {})()
                provider.observe = observe
                owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                              tree_provider=provider)
                with patch.object(self.repo, "union_step", side_effect=AssertionError("textual donor was reacquired")):
                    step, record = owner.merge_step(acc, head, "preview")
                self.assertEqual(step.status, "FAILED")
                self.assertIsNone(step.commit)
                self.assertIsNone(step.tree)
                self.assertEqual(record["merge"]["read_failure"], "PROVIDER_EXIT:126")

    def test_the_command_receives_the_original_requirement_after_enrollment_removal(self):
        self.enroll(self.head)
        address = self.project / "lines" / "merge-tree" / self.head / "DECISION.json"
        expected = self.repo.tree(self.head)
        provider = TreeCommand("the-native-receiver", self.work)
        original = subprocess.Popen
        observed = []

        def launch(argv, *args, **kwargs):
            if argv[:2] == [sys.executable, "-I"]:
                shutil.rmtree(address.parent)
                observed.append(kwargs["env"])
                process = Mock()
                process.returncode = 126
                process.communicate.return_value = ("", "NATIVE_MERGE_DOCUMENT_UNOBSERVED\n")
                return process
            return original(argv, *args, **kwargs)

        owner = Train(self.repo, object(), object(), receipts=self.root / "receipts",
                      tree_provider=provider)
        with patch("svrf.tree_provider.subprocess.Popen", side_effect=launch):
            step, _ = owner.merge_step(self.base, self.head, "preview")
        self.assertEqual(step.status, "FAILED")
        self.assertIsNone(step.tree)
        self.assertEqual(self.repo.tree(self.head), expected)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["SVRF_NATIVE_TREE_REQUIRED"], "1")
        self.assertEqual(observed[0]["SVRF_MERGE_OURS"], self.head)
        self.assertEqual(observed[0]["SVRF_MERGE_THEIRS"], self.base)
        self.assertEqual(observed[0]["SVRF_MERGE_PREPARED_COMMIT"], self.head)


class PreparedCommitTransport(unittest.TestCase):
    def test_only_the_supplied_commit_reaches_the_command(self):
        with tempfile.TemporaryDirectory() as directory:
            provider = TreeCommand("native-receiver", directory)
            for prepared in (None, "a" * 40):
                with self.subTest(prepared=prepared):
                    process = Mock()
                    process.returncode = 0
                    process.communicate.return_value = ("b" * 40 + "\n", "")
                    with patch.dict(os.environ, {"SVRF_MERGE_PREPARED_COMMIT": "foreign"}), \
                            patch.object(provider, "_merge_bases", return_value=["base"]), \
                            patch("svrf.tree_provider.subprocess.Popen", return_value=process) as launch:
                        result = provider.propose("ours", "theirs", prepared_commit=prepared)
                    self.assertEqual(result, ("b" * 40, None))
                    environment = launch.call_args.kwargs["env"]
                    if prepared is None:
                        self.assertNotIn("SVRF_MERGE_PREPARED_COMMIT", environment)
                    else:
                        self.assertEqual(environment["SVRF_MERGE_PREPARED_COMMIT"], prepared)


if __name__ == "__main__":
    unittest.main()

