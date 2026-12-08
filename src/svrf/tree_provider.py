"""The configured merge provider for admission, pair reads, and family folds.

A source-bound JSON return supplies CLEAN with an existing tree, CONFLICT with its
original pair, or UNOBSERVED with its original failed read. Those returns precede
text merging. The older plain tree-id protocol remains available for comparison
against Git's own tree. This module runs and receives the existing command; it does
not merge files. Every invocation retains the original command-process owner.

    SVRF_MERGE_OURS     the pull request's head (git's "ours")
    SVRF_MERGE_THEIRS   the base, or the fold so far (git's "theirs")
    SVRF_MERGE_BASES    their merge bases (`git merge-base --all`), space separated
    SVRF_MERGE_ANCESTOR the exact original parent when replaying one commit
    SVRF_CLONE          the clone the command runs in (also its working directory)
    SVRF_MERGE_PREPARED_COMMIT  the original Git step's prepared commit, when supplied
    SVRF_NATIVE_TREE_REQUIRED  1 when an enrolled head requires its native return;
                               the command must not substitute its legacy path
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .admission import _stop_command, _unique
from .redact import redact

TREE_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def reason_class(reason: str) -> str:
    """The counted part of a reason: `PROVIDER_EXIT:1:<stderr tail>` counts as `PROVIDER_EXIT:1`."""
    return ":".join(reason.split(":")[:2])


class TreeCommand:
    def __init__(self, command: str, root: Path | str, *, timeout: float = 120):
        self.command = command
        self.root = Path(root).expanduser().resolve()
        self.timeout = timeout

    def _merge_bases(self, ours: str, theirs: str) -> list[str] | None:
        done = subprocess.run(["git", "-C", str(self.root), "merge-base", "--all", ours, theirs],
                              capture_output=True, text=True)
        if done.returncode not in (0, 1):
            return None
        return done.stdout.split()

    def _invoke(self, ours: str, theirs: str, *, required: bool = False,
                prepared_commit: str | None = None, cancelled=None,
                ancestor_override: str | None = None) -> tuple[int | None, str, str, str | None]:
        if cancelled is not None and cancelled.is_set():
            return None, "", "", "ADMISSION_CANCELLED"
        bases = self._merge_bases(ours, theirs)
        if bases is None:
            return None, "", "", "MERGE_BASES_UNREAD"
        env = {**os.environ, "SVRF_MERGE_OURS": ours, "SVRF_MERGE_THEIRS": theirs,
               "SVRF_MERGE_BASES": " ".join(bases), "SVRF_CLONE": str(self.root)}
        if ancestor_override is not None:
            if not isinstance(ancestor_override, str) or not TREE_ID.fullmatch(ancestor_override):
                return None, "", "", "MERGE_ANCESTOR_UNREAD"
            read = subprocess.run(["git", "-C", str(self.root), "cat-file", "-t", ancestor_override],
                                  capture_output=True, text=True)
            if read.returncode or read.stdout.strip() != "commit":
                return None, "", "", "MERGE_ANCESTOR_UNREAD"
            env["SVRF_MERGE_ANCESTOR"] = ancestor_override
        else:
            env.pop("SVRF_MERGE_ANCESTOR", None)
        # Enrollment was already observed by the consumer. A disappearing address
        # must not let the command choose its optional legacy route.
        if required:
            env["SVRF_NATIVE_TREE_REQUIRED"] = "1"
        else:
            env.pop("SVRF_NATIVE_TREE_REQUIRED", None)
        if prepared_commit is not None:
            env["SVRF_MERGE_PREPARED_COMMIT"] = prepared_commit
        else:
            env.pop("SVRF_MERGE_PREPARED_COMMIT", None)
        try:
            # The original family owner retains detached readers through return
            # and timeout cleanup, even after the command leader has exited.
            supervisor = str(Path(__file__).with_name("_admission_process.py").resolve())
            proc = subprocess.Popen([sys.executable, "-I", supervisor, self.command],
                                    cwd=str(self.root), env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    start_new_session=True)
        except OSError as error:
            return None, "", "", f"PROVIDER_UNAVAILABLE:{type(error).__name__}"
        try:
            deadline = time.monotonic() + self.timeout
            while True:
                if cancelled is not None and cancelled.is_set():
                    _stop_command(proc)
                    return None, "", "", "ADMISSION_CANCELLED"
                remaining = max(0, deadline - time.monotonic())
                try:
                    stdout, stderr = proc.communicate(
                        timeout=min(remaining, 0.25) if cancelled is not None else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() < deadline:
                        continue
                    _stop_command(proc)
                    return None, "", "", "PROVIDER_TIMEOUT"
        except BaseException:
            _stop_command(proc)
            raise
        return proc.returncode, stdout, redact(stderr, env), None

    def propose(self, ours: str, theirs: str, *, required: bool = False,
                prepared_commit: str | None = None) -> tuple[str | None, str | None]:
        """The original optional tree-id protocol and comparison path."""
        code, stdout, stderr, reason = self._invoke(
            ours, theirs, required=required, prepared_commit=prepared_commit)
        if reason:
            return None, reason
        if code != 0:
            tail = [line.strip() for line in stderr.splitlines() if line.strip()]
            return None, f"PROVIDER_EXIT:{code}" + (f":{tail[-1][:160]}" if tail else "")
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if not lines or not TREE_ID.fullmatch(lines[0]):
            return None, "PROVIDER_OUTPUT_INVALID"
        return lines[0], None

    def observe(self, ours: str, theirs: str, *, required: bool = False,
                prepared_commit: str | None = None, cancelled=None,
                ancestor_override: str | None = None) -> dict:
        """Receive one source-bound merge result from the configured command.

        Full JSON returns carry their original conflict pair or unavailable read.
        A plain tree id identifies the older comparison protocol explicitly.
        """
        code, stdout, stderr, reason = self._invoke(
            ours, theirs, required=required, prepared_commit=prepared_commit, cancelled=cancelled,
            ancestor_override=ancestor_override)
        return self._receive(ours, theirs, code, stdout, stderr, reason,
                             ancestor_override=ancestor_override)

    def _receive(self, ours: str, theirs: str, code: int | None, stdout: str,
                 stderr: str, reason: str | None = None, *, ancestor_override: str | None = None) -> dict:
        """Check the returned source and existing tree, retaining the complete result."""

        def unavailable(failure, value=None):
            return {"status": "UNOBSERVED", "tree": None, "conflicts": [],
                    "head": ours, "base": theirs, "ancestor_override": ancestor_override,
                    "read_failure": failure,
                    "provider_return": value if value is not None else {
                        "exit": code, "stdout": stdout, "stderr": stderr}}

        if reason:
            return unavailable(reason)
        text = stdout.strip() or stderr.strip()
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if code == 0 and lines and TREE_ID.fullmatch(lines[0]):
            return {"status": "LEGACY", "tree": lines[0], "conflicts": []}
        try:
            value = json.loads(text, object_pairs_hook=_unique)
        except (ValueError, TypeError, RecursionError):
            return unavailable(f"PROVIDER_OUTPUT_UNOBSERVED:{code}")
        if (not isinstance(value, dict) or value.get("base") != theirs
                or value.get("head") != ours or value.get("ancestor_override") != ancestor_override
                or ("lane_order" in value and value["lane_order"] != [ours, theirs])):
            return unavailable("PROVIDER_OCCURRENCE_UNOBSERVED", value)
        status = value.get("status")
        if status not in ("CLEAN", "CONFLICT", "UNOBSERVED"):
            return unavailable("PROVIDER_STATUS_UNOBSERVED", value)
        if code != {"CLEAN": 0, "CONFLICT": 1, "UNOBSERVED": 126}[status]:
            return unavailable("PROVIDER_EXIT_DISAGREES", value)
        paths = value.get("conflicts")
        if (not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths)
                or bool(paths) != (status == "CONFLICT")):
            return unavailable("PROVIDER_CONFLICTS_UNOBSERVED", value)
        if status == "CLEAN":
            tree = value.get("tree")
            if not isinstance(tree, str) or not TREE_ID.fullmatch(tree):
                return unavailable("PROVIDER_TREE_UNOBSERVED", value)
            read = subprocess.run(["git", "-C", str(self.root), "cat-file", "-t", tree],
                                  capture_output=True, text=True)
            if read.returncode or read.stdout.strip() != "tree":
                return unavailable("PROVIDER_TREE_UNOBSERVED", value)
        elif value.get("tree") is not None:
            return unavailable("PROVIDER_TREE_DISAGREES", value)
        if status == "UNOBSERVED" and (not isinstance(value.get("read_failure"), str)
                                        or not value["read_failure"]):
            return unavailable("PROVIDER_REASON_UNOBSERVED", value)
        return value
