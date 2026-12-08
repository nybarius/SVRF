"""A terminal admission attempt is published, once, as a commit a native reader can fetch.

The commit's tree holds the attempt's terminal record and its progress log byte for byte.
Publication happens after the record is durable and never changes the admission.
"""
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from fakes import DaemonGitHub, DaemonRepo, FakeGate
from test_daemon import daemon
from svrf.admission_attempt import AdmissionAttempt
from svrf.errors import ReadFailed
from svrf.git import RealGit

HEAD, BASE = "a" * 40, "b" * 40


def git(root, *args, input=None):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, input=input, check=True).stdout


class RealGitPublication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        git(self.root, "init", "-q")

    def test_files_are_one_parentless_write_once_commit_under_the_remote_attempts(self):
        files = {"attempt.json": b'{"stage": "complete"}\n', "progress.jsonl": b'{"kind": "start"}\n'}
        published = RealGit(self.root).publish_attempt("0f" * 16, files)
        ref = "refs/remotes/origin/attempts/" + "0f" * 16
        self.assertEqual(published["ref"], ref)
        self.assertEqual(git(self.root, "rev-parse", ref).decode().strip(), published["commit"])
        self.assertEqual(git(self.root, "rev-list", "--parents", "-n", "1", ref).decode().split(),
                         [published["commit"]])
        self.assertEqual(git(self.root, "ls-tree", "--name-only", ref).decode().split(),
                         ["attempt.json", "progress.jsonl"])
        for name, data in files.items():
            self.assertEqual(git(self.root, "cat-file", "blob", f"{ref}:{name}"), data)
        with self.assertRaises(ReadFailed):
            RealGit(self.root).publish_attempt("0f" * 16, {"attempt.json": b"{}\n"})
        self.assertEqual(git(self.root, "rev-parse", ref).decode().strip(), published["commit"])

    def test_an_attempt_id_that_is_not_hex_names_no_reference(self):
        for bad in ("", "../main", "ABC", "a b"):
            with self.assertRaises(ReadFailed):
                RealGit(self.root).publish_attempt(bad, {"attempt.json": b"{}\n"})
        self.assertEqual(git(self.root, "for-each-ref").decode(), "")


class AttemptPublication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = []

    def publish(self, attempt_id, files):
        self.calls.append((attempt_id, dict(files)))
        return {"ref": "refs/remotes/origin/attempts/" + attempt_id, "commit": "c" * 40}

    def attempt(self, publish):
        return AdmissionAttempt(self.root, 7, HEAD, BASE, publish=publish)

    def test_the_durable_terminal_record_and_its_progress_are_published_once(self):
        attempt = self.attempt(self.publish)
        attempt.progress_file.parent.mkdir(parents=True)
        attempt.progress_file.write_bytes(b'{"kind": "note"}\n')
        value, failure, _ = attempt.run(lambda: ({"verdict": "MERGEABLE"}, None, 0.5))
        self.assertEqual((value, failure), ({"verdict": "MERGEABLE"}, None))
        attempt.snapshot()
        self.assertEqual(len(self.calls), 1)
        attempt_id, files = self.calls[0]
        self.assertEqual(attempt_id, attempt._data["attempt_id"])
        self.assertEqual(sorted(files), ["attempt.json", "progress.jsonl"])
        self.assertEqual(files["progress.jsonl"], b'{"kind": "note"}\n')
        published = json.loads(files["attempt.json"])
        self.assertEqual((published["stage"], published["terminal_disposition"]), ("complete", "ADMITTED"))
        self.assertEqual((published["pr"], published["head"], published["base"]), (7, HEAD, BASE))
        self.assertNotIn("publication", published)
        record = json.loads(attempt.path.read_text())
        self.assertEqual(record["publication"], {"ref": "refs/remotes/origin/attempts/" + attempt_id,
                                                 "commit": "c" * 40, "files": ["attempt.json", "progress.jsonl"]})

    def test_a_failed_publication_is_recorded_and_the_admission_is_unchanged(self):
        def refuse(attempt_id, files):
            raise OSError("clone unavailable")

        attempt = self.attempt(refuse)
        value, failure, _ = attempt.run(lambda: ({"verdict": "HELD"}, None, 0.5))
        self.assertEqual((value, failure), ({"verdict": "HELD"}, None))
        record = json.loads(attempt.path.read_text())
        self.assertEqual((record["stage"], record["terminal_disposition"]), ("complete", "HELD"))
        self.assertEqual(record["publication"], {"failure": "ATTEMPT_PUBLICATION_FAILED:OSError"})

    def test_an_execution_failure_is_published_with_its_terminal_record(self):
        attempt = self.attempt(self.publish)

        def fail():
            raise RuntimeError("admission process lost")

        with self.assertRaises(RuntimeError):
            attempt.run(fail)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(sorted(self.calls[0][1]), ["attempt.json"])
        published = json.loads(self.calls[0][1]["attempt.json"])
        self.assertEqual(published["terminal_disposition"], "EXECUTION_FAILED")

    def test_without_a_publisher_or_durable_storage_nothing_is_published(self):
        attempt = self.attempt(None)
        attempt.run(lambda: ({"verdict": "MERGEABLE"}, None, 0.5))
        self.assertNotIn("publication", json.loads(attempt.path.read_text()))
        unsaved = AdmissionAttempt(self.root, 8, HEAD, BASE, persist=False, publish=self.publish)
        unsaved.run(lambda: ({"verdict": "MERGEABLE"}, None, 0.5))
        self.assertEqual(self.calls, [])


class PublishingRepo(DaemonRepo):
    def __init__(self, prs, **kw):
        super().__init__(prs, **kw)
        self.published = []

    def publish_attempt(self, attempt_id, files):
        self.published.append((attempt_id, json.loads(files["attempt.json"])))
        return {"ref": "refs/remotes/origin/attempts/" + attempt_id, "commit": "d" * 40}


class DaemonPublication(unittest.TestCase):
    def test_each_owned_attempt_is_published_through_the_daemons_clone(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = PublishingRepo([1, 2])
        release = threading.Event()

        def admission(head, base):
            release.wait(8)
            return {"verdict": "MERGEABLE", "residuals": []}

        owner = daemon(repo, DaemonGitHub(repo), FakeGate(repo), admission, Path(temp.name),
                       jobs=2, admission_jobs=2, tick_seconds=0.05)
        owner.tick()
        self.assertEqual(repo.published, [])
        release.set()
        while owner.inflight:
            owner.tick(drain=True)
        owner.close()
        self.assertEqual(sorted(record["pr"] for _, record in repo.published), [1, 2])
        self.assertTrue(all(record["stage"] == "complete" for _, record in repo.published))
        self.assertEqual(len({attempt_id for attempt_id, _ in repo.published}), 2)


if __name__ == "__main__":
    unittest.main()
