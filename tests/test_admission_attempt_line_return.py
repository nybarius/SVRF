"""A terminal admission attempt is a return a line captures, written once under the line root."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import fakes  # noqa: F401  (puts src on the path, as the suite does)
from svrf.admission_attempt import AdmissionAttempt

HEAD = "3c1e81a8e33feca25ee610bf712d4254f12436a2"
BASE = "d98b166faeba08abb6467b187e6e0be6170ba09e"


class AttemptLineReturn(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.line = Path(self.temp.name) / "line"
        self.line.mkdir()

    def attempt(self, verdict="MERGEABLE", head=HEAD, pr=9895):
        with mock.patch.dict(os.environ, {"SVRF_LINE_ROOT": str(self.line)}):
            attempt = AdmissionAttempt(self.state, pr, head, BASE)
            attempt.run(lambda: ({"verdict": verdict, "residuals": []}, None, 1.5))
            return attempt

    def returned(self, attempt, head=HEAD, pr=9895):
        return self.line / "lines" / "train" / "attempts" / f"pr{pr}" / head / f"{attempt._data['attempt_id']}.json"

    def test_the_terminal_record_is_returned_byte_for_byte(self):
        attempt = self.attempt()
        path = self.returned(attempt)
        self.assertTrue(path.is_file(), "a terminal attempt left no return at the line root")
        self.assertEqual(path.read_bytes(), attempt.path.read_bytes())
        record = json.loads(path.read_text())
        self.assertEqual((record["pr"], record["head"], record["base"], record["terminal_disposition"]),
                         (9895, HEAD, BASE, "ADMITTED"))

    def test_an_unfinished_attempt_returns_nothing(self):
        with mock.patch.dict(os.environ, {"SVRF_LINE_ROOT": str(self.line)}):
            AdmissionAttempt(self.state, 9895, HEAD, BASE).update(stage="command")
        self.assertFalse((self.line / "lines").exists())

    def test_a_return_is_never_overwritten(self):
        attempt = self.attempt()
        path = self.returned(attempt)
        path.write_text("kept\n")
        with mock.patch.dict(os.environ, {"SVRF_LINE_ROOT": str(self.line)}):
            attempt.update(result={"verdict": "HELD"})
        self.assertEqual(path.read_text(), "kept\n")

    def test_no_root_or_a_missing_root_writes_nothing_and_the_attempt_completes(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SVRF_LINE_ROOT", None)
            attempt = AdmissionAttempt(self.state, 9895, HEAD, BASE)
            attempt.run(lambda: ({"verdict": "HELD", "residuals": []}, None, 0.1))
        self.assertEqual(json.loads(attempt.path.read_text())["terminal_disposition"], "HELD")
        with mock.patch.dict(os.environ, {"SVRF_LINE_ROOT": str(self.line / "absent")}):
            attempt = AdmissionAttempt(self.state, 9895, HEAD, BASE)
            attempt.run(lambda: ({"verdict": "HELD", "residuals": []}, None, 0.1))
        self.assertFalse((self.line / "absent").exists())
        self.assertFalse((self.line / "lines").exists())

    def test_a_head_that_is_not_a_full_commit_writes_nothing(self):
        self.attempt(head="h1")
        self.assertFalse((self.line / "lines").exists())


if __name__ == "__main__":
    unittest.main()
