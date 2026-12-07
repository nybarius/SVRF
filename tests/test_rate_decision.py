"""The original train and discovery consume source-bound allowance returns."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fakes import Admission, Clock, DaemonGitHub, DaemonRepo, FakeGate, FakeGitHub, FakeRepo
from test_daemon import daemon
from svrf.app import build
from svrf.config import ConfigError, from_dict
from svrf.errors import ReadFailed
from svrf.rate_decision import receive, receive_budget
from svrf.train import Train


def returned(source, disposition):
    return {"schema": "svrf.rate-decision/1", "source": deepcopy(source),
            "disposition": disposition, "native": {"test_receipt": "original callback return"}}


class RateDecisionReceiving(unittest.TestCase):
    def setUp(self):
        self.source = {"observed": True, "remaining": 200, "required": 200, "retry": False,
                       "resource": "core", "budget": {"core": {"remaining": 200, "reset": 900}},
                       "read_failure": None}

    def test_changed_and_bool_for_integer_sources_are_refused(self):
        for field, value in (("required", 199), ("observed", 1), ("remaining", 200.0)):
            with self.subTest(field=field):
                def changed(source):
                    result = returned(source, 0)
                    result["source"][field] = value
                    return result
                with self.assertRaisesRegex(ReadFailed, "RATE_DECISION_SOURCE_UNOBSERVED"):
                    receive(changed, self.source)

    def test_mutating_the_callback_argument_cannot_change_the_original_source(self):
        original = deepcopy(self.source)
        def changed(source):
            source["budget"]["core"]["remaining"] = 900
            return returned(source, 0)
        with self.assertRaisesRegex(ReadFailed, "RATE_DECISION_SOURCE_UNOBSERVED"):
            receive(changed, self.source)
        self.assertEqual(self.source, original)

    def test_malformed_or_unreceived_native_returns_are_refused(self):
        variants = [("schema", "different"), ("native", {}), ("native", None),
                    ("disposition", True), ("disposition", -1), ("disposition", 3)]
        for field, value in variants:
            with self.subTest(field=field, value=value):
                def malformed(source):
                    result = returned(source, 0)
                    result[field] = value
                    return result
                with self.assertRaises(ReadFailed):
                    receive(malformed, self.source)
        with self.assertRaises(ReadFailed):
            receive(lambda source: None, self.source)

    def test_resource_acquisition_stops_at_the_first_unserved_native_return(self):
        seen = []
        budget = {"z": {"remaining": 300}, "core": {"remaining": 200}, "m": {"remaining": 0}}
        def owner(source):
            seen.append(deepcopy(source))
            return returned(source, 0 if source["resource"] == "core" else 2)
        results = list(receive_budget(owner, budget, 200, False))
        self.assertEqual([row["resource"] for row in seen], ["core", "m"])
        self.assertEqual([row["disposition"] for row in results], [0, 2])
        self.assertTrue(all(row["budget"] == budget for row in seen))


class RateDecisionConsumers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def owner(self, callback, *, retries=3):
        clock = Clock()
        repo = FakeRepo([17])
        gh, gate = FakeGitHub(repo, clock=clock), FakeGate(repo)
        owner = Train(repo, gh, gate, receipts=self.root / "receipts", clock=clock, sleep=clock.sleep,
                      rate_decision=callback, rate_retries=retries, rate_floor=200,
                      poll_seconds=0, status_checks=False, pr_comments=False)
        return owner, repo, gh, gate

    def test_native_retry_then_exhaustion_withholds_the_original_snapshot(self):
        seen, codes = [], iter((1, 1, 2))
        def native(source):
            seen.append(deepcopy(source))
            return returned(source, next(codes))
        owner, repo, gh, gate = self.owner(native)
        budget = {"core": {"remaining": 0, "reset": owner.clock() + 30}}
        with patch.object(gh, "rate_limit", return_value=budget), \
                patch.object(gh, "snapshot", wraps=gh.snapshot) as listing:
            receipt = owner.run([17])
        listing.assert_not_called()
        self.assertEqual([row["retry"] for row in seen], [True, True, False])
        self.assertEqual(receipt["rate_decisions"], [returned(source, code)
                         for source, code in zip(seen, (1, 1, 2))])
        self.assertEqual(len(receipt["rate_waits"]), 2)
        self.assertEqual((repo.pushes, gh.merged, gate.trees, receipt["holds"]), ([], [], [], []))

    def test_last_native_served_read_can_land(self):
        seen, codes = [], iter((1, 1, 0))
        def native(source):
            seen.append(deepcopy(source))
            return returned(source, next(codes))
        owner, _, gh, gate = self.owner(native)
        budgets = [{"core": {"remaining": amount, "reset": owner.clock() + 30}}
                   for amount in (0, 0, 200)]
        with patch.object(gh, "rate_limit", side_effect=budgets):
            receipt = owner.run([17])
        self.assertEqual(gh.merged, [17])
        self.assertEqual(len(gate.trees), 1)
        self.assertEqual(len(receipt["rate_waits"]), 2)
        self.assertEqual([row["remaining"] for row in seen], [0, 0, 200])

    def test_missing_api_observation_is_received_by_native_without_fallback(self):
        seen, codes = [], iter((1, 2))
        def native(source):
            seen.append(deepcopy(source))
            return returned(source, next(codes))
        owner, repo, gh, gate = self.owner(native, retries=2)
        with patch.object(gh, "rate_limit", side_effect=ReadFailed("RATE_SOURCE_ABSENT")), \
                patch.object(gh, "snapshot", wraps=gh.snapshot) as listing:
            receipt = owner.run([17])
        listing.assert_not_called()
        self.assertEqual([row["retry"] for row in seen], [True, False])
        for source in seen:
            self.assertEqual(source, {"observed": False, "remaining": 0, "required": 200,
                             "retry": source["retry"], "resource": None, "budget": None,
                             "read_failure": "RATE_SOURCE_ABSENT"})
        self.assertEqual(len(receipt["rate_decisions"]), 2)
        self.assertEqual((repo.pushes, gh.merged, gate.trees, receipt["holds"]), ([], [], [], []))

    def test_unread_native_return_cannot_use_the_incumbents_sufficient_budget(self):
        def throws(source):
            raise ValueError("unavailable native receipt")
        for callback in (throws, lambda source: {**returned(source, 0), "native": {}}):
            with self.subTest(callback=callback):
                owner, repo, gh, gate = self.owner(callback)
                with patch.object(gh, "rate_limit", return_value={"core": {"remaining": 5000}}), \
                        patch.object(gh, "snapshot", wraps=gh.snapshot) as listing:
                    receipt = owner.run([17])
                listing.assert_not_called()
                self.assertTrue(any(row["reason"].startswith("RATE_DECISION_") for row in receipt["alerts"]))
                self.assertEqual((repo.pushes, gh.merged, gate.trees, receipt["holds"]), ([], [], [], []))

    def test_a_later_resource_failure_retains_the_first_original_native_return(self):
        def native(source):
            if source["resource"] == "later":
                raise ReadFailed("LATER_NATIVE_RETURN_ABSENT")
            return returned(source, 0)
        owner, _, gh, _ = self.owner(native)
        with patch.object(gh, "rate_limit", return_value={"core": {"remaining": 5000},
                                                         "later": {"remaining": 5000}}), \
                patch.object(gh, "snapshot", wraps=gh.snapshot) as listing:
            receipt = owner.run([17])
        listing.assert_not_called()
        self.assertEqual(len(receipt["rate_decisions"]), 1)
        self.assertEqual(receipt["rate_decisions"][0]["source"]["resource"], "core")
        self.assertEqual(receipt["alerts"][-1]["reason"], "LATER_NATIVE_RETURN_ABSENT")

    def test_no_read_budget_does_not_call_the_api_or_native_owner(self):
        callback = Mock()
        owner, _, gh, _ = self.owner(callback, retries=0)
        with patch.object(gh, "rate_limit") as read, patch.object(gh, "snapshot") as listing:
            receipt = owner.run([17])
        read.assert_not_called()
        listing.assert_not_called()
        callback.assert_not_called()
        self.assertEqual(receipt["alerts"][-1]["reason"], "RATE_BUDGET_UNOBSERVED:RETRIES_EXHAUSTED")

    def test_daemon_discovery_retains_the_native_refusal_and_observed_reset(self):
        seen = []
        def native(source):
            seen.append(deepcopy(source))
            return returned(source, 2)
        repo = DaemonRepo([17])
        gh, admission = DaemonGitHub(repo), Admission()
        owner = daemon(repo, gh, FakeGate(repo), admission, self.root, rate_decision=native)
        self.addCleanup(owner.close)
        self.assertIs(owner.train_options["rate_decision"], native)
        budget = {"core": {"remaining": 0, "reset": 1800000010}}
        with patch.object(gh, "rate_limit", return_value=budget), patch.object(gh, "snapshot") as listing:
            result = owner.tick()
        listing.assert_not_called()
        self.assertEqual(result["tick"], "RATE_FLOOR")
        self.assertEqual(result["retry_at"], 1800000010)
        self.assertEqual(seen[0]["retry"], False)
        self.assertEqual(result["rate_decisions"], [returned(seen[0], 2)])
        state = json.loads(owner.state_path.read_text())
        self.assertEqual(state["last_tick"]["rate_decisions"], result["rate_decisions"])
        self.assertEqual(state["held"], {})
        self.assertEqual(admission.calls, [])

    def test_daemon_missing_budget_and_native_failure_are_unobserved(self):
        for failure in ("api", "native"):
            with self.subTest(failure=failure):
                seen = []
                def native(source):
                    seen.append(deepcopy(source))
                    if failure == "native":
                        raise ReadFailed("NATIVE_RATE_UNAVAILABLE")
                    return returned(source, 2)
                repo = DaemonRepo([17])
                gh, admission = DaemonGitHub(repo), Admission()
                owner = daemon(repo, gh, FakeGate(repo), admission, self.root / failure, rate_decision=native)
                self.addCleanup(owner.close)
                values = ({"side_effect": ReadFailed("API_RATE_UNAVAILABLE")} if failure == "api"
                          else {"return_value": {"core": {"remaining": 5000}}})
                with patch.object(gh, "rate_limit", **values), patch.object(gh, "snapshot") as listing:
                    result = owner.tick()
                listing.assert_not_called()
                self.assertEqual(result["tick"], "RETRY")
                self.assertEqual(result["reason"], "API_RATE_UNAVAILABLE" if failure == "api" else "NATIVE_RATE_UNAVAILABLE")
                self.assertEqual(seen[0]["observed"], failure != "api")
                self.assertEqual(admission.calls, [])


class RateDecisionWiring(unittest.TestCase):
    def test_factory_installs_one_receiver_in_both_existing_consumers(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = from_dict({"repo": "example/project", "clone": tmp, "state_dir": tmp,
                                "gate": {"commands": ["make test"]},
                                "train": {"rate_decision_driver": "rate_test_owner:factory"}})
            callback = lambda source: returned(source, 0)
            factory = Mock(return_value=callback)
            with patch.dict(sys.modules, {"rate_test_owner": SimpleNamespace(factory=factory)}):
                owner = build(config, github=object())
            self.addCleanup(owner.close)
            factory.assert_called_once_with(config)
            self.assertIs(owner.rate_decision, callback)
            self.assertIs(owner.train_options["rate_decision"], callback)
            train = Train(owner.git, owner.gh, owner.gate, receipts=owner.receipts, **owner.train_options)
            self.assertIs(train.rate_decision, callback)

    def test_invalid_configured_receiver_refuses_configuration(self):
        minimal = {"repo": "example/project", "gate": {"commands": ["make test"]}}
        with self.assertRaises(ConfigError):
            from_dict({**minimal, "train": {"rate_decision_driver": True}})
        for name in ("missing_rate_owner:factory", "missing_separator"):
            with self.subTest(name=name), self.assertRaises(ConfigError):
                build(from_dict({**minimal, "train": {"rate_decision_driver": name}}), github=object())
        with patch.dict(sys.modules, {"rate_test_owner": SimpleNamespace(factory=lambda config: None)}):
            with self.assertRaises(ConfigError):
                build(from_dict({**minimal, "train": {"rate_decision_driver": "rate_test_owner:factory"}}), github=object())

    def test_default_configuration_requires_no_native_receiver(self):
        config = from_dict({"repo": "example/project", "gate": {"commands": ["make test"]}})
        owner = build(config, github=object())
        self.addCleanup(owner.close)
        self.assertEqual(config.train.rate_decision_driver, "")
        self.assertIsNone(owner.rate_decision)
        self.assertNotIn("rate_decision", owner.train_options)


if __name__ == "__main__":
    unittest.main()
