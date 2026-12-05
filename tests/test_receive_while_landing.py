"""A running landing does not idle the admission slots (train.between_seconds).

While a gate runs, the train serves the owner between polls of the gate on the owner's
own thread: finished admission reads are received (holds, retries, admits) and a free
slot reads a new head. What they admit lands in the landing that follows. A gate that
waits for memory is served before any admission read that waits with it.
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from fakes import DaemonGitHub, DaemonRepo, FakeGate, FakeGitHub, FakeRepo
from test_daemon import daemon
from test_train import train
from svrf.gate import MemoryGuard


def until(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


class ReceiveWhileLanding(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)

    def start(self, owner):
        result, errors = {}, []

        def tick():
            try:
                result.update(owner.tick())
            except BaseException as error:
                errors.append(repr(error))

        thread = threading.Thread(target=tick)
        thread.start()
        return thread, result, errors

    def exercise(self, *, between_seconds):
        repo = DaemonRepo([1, 2])
        gh = DaemonGitHub(repo)
        # room for the gate and one admission read at once
        memory = MemoryGuard(need_gb=10, reserve_gb=8, available_gb=lambda: 28, poll=0.01)
        first_release = threading.Event()
        second_started, second_release = threading.Event(), threading.Event()
        gate_started, gate_release = threading.Event(), threading.Event()
        calls = []

        def admission(head, base):
            calls.append((head, base))
            started, release = ((None, first_release) if head == "h1"
                                else (second_started, second_release))
            if started is not None:
                started.set()
            if not release.wait(10):
                raise RuntimeError("admission fixture was not released")
            return {"verdict": "MERGEABLE", "residuals": []}

        class HeldGate(FakeGate):
            def run(self, base, commit, label=""):
                if not gate_started.is_set():
                    gate_started.set()
                    if not gate_release.wait(10):
                        raise RuntimeError("gate fixture was not released")
                return super().run(base, commit, label)

        gate = HeldGate(repo)
        owner = daemon(repo, gh, gate, admission, self.path, jobs=1, memory=memory,
                       admission_jobs=1, admission_round_reads=1, tick_seconds=8,
                       between_seconds=between_seconds)
        thread, result, errors = self.start(owner)
        observed = {}
        try:
            first_release.set()
            self.assertTrue(gate_started.wait(5))
            observed["read_during_gate"] = second_started.wait(0.5 if between_seconds is None else 5)
            observed["calls_during_gate"] = list(calls)
            if observed["read_during_gate"]:
                second_release.set()
                observed["received_during_gate"] = until(lambda: not owner.inflight)
            observed["merged_during_gate"] = list(gh.merged)
        finally:
            first_release.set()
            second_release.set()
            gate_release.set()
            thread.join(15)
            while owner.inflight:
                owner.tick(drain=True)
            owner.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        return observed, result, gh, gate, memory, calls

    def test_a_freed_slot_reads_and_its_admit_lands_next_while_the_gate_runs(self):
        observed, result, gh, gate, memory, calls = self.exercise(between_seconds=0.02)
        self.assertTrue(observed["read_during_gate"], "the freed slot waited out the running gate")
        self.assertEqual(observed["calls_during_gate"], [("h1", "c0"), ("h2", "c0")])
        self.assertTrue(observed["received_during_gate"], "a finished read waited out the running gate")
        self.assertEqual(observed["merged_during_gate"], [], "publication crossed the unfinished gate")
        # #2 was read against c0 while #1 gated; the landing that follows folds it onto the landed #1.
        self.assertEqual(gh.merged, [1, 2])
        self.assertEqual(gate.trees, ["T0,1", "T0,1,2"])
        self.assertEqual(len(result["receipts"]), 2)
        self.assertEqual(result["admitted"], [1, 2])
        self.assertEqual(memory.running, 0)

    def test_without_between_seconds_the_landing_still_owns_the_thread(self):
        observed, result, gh, gate, memory, calls = self.exercise(between_seconds=None)
        self.assertFalse(observed["read_during_gate"])
        self.assertEqual(observed["calls_during_gate"], [("h1", "c0")])
        self.assertEqual(gh.merged, [1, 2])
        self.assertEqual(memory.running, 0)

    def test_a_waiting_gate_takes_the_released_reservation_before_a_waiting_read(self):
        memory = MemoryGuard(need_gb=10, reserve_gb=8, available_gb=lambda: 18, poll=0.01)  # one at a time
        order = []
        holder = memory.admit()
        holder.__enter__()

        def take(name, **options):
            with memory.admit(**options):
                order.append(name)

        read = threading.Thread(target=take, args=("read",))
        read.start()
        time.sleep(0.05)  # the read waits first
        gate = threading.Thread(target=take, args=("gate",), kwargs={"gate": True})
        gate.start()
        self.assertTrue(until(lambda: memory.gates_waiting == 1))
        holder.__exit__(None, None, None)
        read.join(5)
        gate.join(5)
        self.assertEqual(order, ["gate", "read"])
        self.assertEqual((memory.running, memory.gates_waiting), (0, 0))

    def test_bisection_gates_serve_between_too(self):
        repo = FakeRepo([1, 2])
        served, during = [], []

        class CountingGate(FakeGate):
            def run(self, base, commit, label=""):
                start = len(served)
                time.sleep(0.15)
                result = super().run(base, commit, label)
                during.append(len(served) - start)
                return result

        gate = CountingGate(repo, bad=(2,))
        t = train(repo, FakeGitHub(repo), gate, self.path, between=lambda: served.append(1),
                  between_seconds=0.01)
        receipt = t.run([1, 2])
        self.assertEqual([m["number"] for m in receipt["merges"]], [1])
        self.assertEqual([h["number"] for h in receipt["holds"]], [2])
        # the red family, then the bisection's own gate(s) on this thread's settle path
        self.assertTrue(receipt["splits"])
        self.assertGreaterEqual(len(during), 2)
        self.assertTrue(all(count > 0 for count in during), during)

    def test_a_failing_between_is_recorded_once_and_the_landing_completes(self):
        repo = FakeRepo([1])
        calls = []

        def between():
            calls.append(1)
            raise RuntimeError("owner read failed")

        t = train(repo, FakeGitHub(repo), FakeGate(repo, delay=0.1), self.path, between=between,
                  between_seconds=0.01)
        receipt = t.run([1])
        self.assertEqual([m["number"] for m in receipt["merges"]], [1])
        self.assertEqual(len(calls), 1)
        self.assertEqual([a["alert"] for a in receipt["alerts"] if a["alert"] == "BETWEEN_FAILED"],
                         ["BETWEEN_FAILED"])


if __name__ == "__main__":
    unittest.main()
