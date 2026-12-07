"""An optional tree provider for the family merges (`[merge] tree_command`).

The command is an alternative merge engine. For each merge step the train builds (a pull
request's head merged with the base or the fold so far), it is run in the train's clone
with the step's sides and merge bases in its environment, and prints the tree it would
produce. The train always computes git's own merge tree as well and uses the proposed
tree only when it is the identical tree; this module only runs the command and reads its
answer. Failures return a reason; the train's original consumer decides whether
the provider is optional or required for this head.

    SVRF_MERGE_OURS     the pull request's head (git's "ours")
    SVRF_MERGE_THEIRS   the base, or the fold so far (git's "theirs")
    SVRF_MERGE_BASES    their merge bases (`git merge-base --all`), space separated
    SVRF_CLONE          the clone the command runs in (also its working directory)
    SVRF_MERGE_PREPARED_COMMIT  the original Git step's prepared commit, when supplied
    SVRF_NATIVE_TREE_REQUIRED  1 when an enrolled head requires its native return;
                               the command must not substitute its legacy path
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from .admission import _stop_command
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

    def propose(self, ours: str, theirs: str, *, required: bool = False,
                prepared_commit: str | None = None) -> tuple[str | None, str | None]:
        """(tree, None) when the command printed a tree id, else (None, reason).

        A required call carries that fact to the receiver even if its address moves.
        """
        bases = self._merge_bases(ours, theirs)
        if bases is None:
            return None, "MERGE_BASES_UNREAD"
        env = {**os.environ, "SVRF_MERGE_OURS": ours, "SVRF_MERGE_THEIRS": theirs,
               "SVRF_MERGE_BASES": " ".join(bases), "SVRF_CLONE": str(self.root)}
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
            return None, f"PROVIDER_UNAVAILABLE:{type(error).__name__}"
        try:
            stdout, stderr = proc.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            _stop_command(proc)
            return None, "PROVIDER_TIMEOUT"
        except BaseException:
            _stop_command(proc)
            raise
        if proc.returncode != 0:
            tail = [line.strip() for line in redact(stderr, env).splitlines() if line.strip()]
            return None, f"PROVIDER_EXIT:{proc.returncode}" + (f":{tail[-1][:160]}" if tail else "")
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if not lines or not TREE_ID.fullmatch(lines[0]):
            return None, "PROVIDER_OUTPUT_INVALID"
        return lines[0], None
