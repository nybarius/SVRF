"""The train's GitHub reads and comments spend its own App's allowance, not the account's that workers share."""
import json
import os
import subprocess
import unittest
from unittest import mock

import fakes  # noqa: F401  (puts src on the path, as the suite does)
from svrf.errors import ReadFailed
from svrf.github import RealGitHub, app_identity

REPO = "o/r"


def done(stdout="{}", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class AppIdentity(unittest.TestCase):
    def calls(self, hub, action):
        seen = []

        def run(argv, **kwargs):
            seen.append((argv, (kwargs.get("env") or {}).get("GH_TOKEN")))
            return done(json.dumps({"resources": {"core": {"remaining": 4000, "reset": 1}}, "merged": True,
                                    "sha": "c" * 40}))
        with mock.patch("svrf.github.subprocess.run", side_effect=run):
            action(hub)
        return seen

    def test_reads_and_comments_carry_the_app_token(self):
        hub = RealGitHub(REPO, identity=lambda: "app-token")
        seen = self.calls(hub, lambda h: (h.rate_limit(), h.comment(7, "x")))
        self.assertEqual([token for _, token in seen], ["app-token", "app-token"])

    def test_the_merge_stays_with_the_account(self):
        hub = RealGitHub(REPO, identity=lambda: "app-token")
        seen = self.calls(hub, lambda h: h.merge(7, "a" * 40))
        self.assertEqual(len(seen), 1)
        self.assertIsNone(seen[0][1], "the merge was made as the App before its branch protection was read")

    def test_without_an_identity_nothing_changes(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_TOKEN", None)
            hub = RealGitHub(REPO)
            seen = self.calls(hub, lambda h: h.rate_limit())
        self.assertIsNone(seen[0][1])

    def test_an_app_that_cannot_mint_is_a_failed_read_not_the_account(self):
        def refuse():
            raise RuntimeError("mint")
        hub = RealGitHub(REPO, identity=refuse)
        with mock.patch("svrf.github.subprocess.run") as run:
            with self.assertRaises(ReadFailed) as caught:
                hub.rate_limit()
        run.assert_not_called()
        self.assertEqual(caught.exception.reason, "GITHUB_APP_TOKEN_UNOBSERVED")

    def test_no_configuration_is_no_identity(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SVRF_GITHUB_APP", None)
            self.assertIsNone(app_identity())


if __name__ == "__main__":
    unittest.main()
