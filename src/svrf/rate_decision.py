"""Receive an optional allowance owner's answer on its exact observations."""

from __future__ import annotations

from copy import deepcopy
import json

from .errors import ReadFailed


def receive(receiver, source: dict) -> dict:
    original = deepcopy(source)
    try:
        result = receiver(deepcopy(original))
    except ReadFailed:
        raise
    except Exception as error:
        raise ReadFailed("RATE_DECISION_UNOBSERVED:" + type(error).__name__) from error
    if (type(result) is not dict
            or set(result) != {"schema", "source", "disposition", "native"}
            or result.get("schema") != "svrf.rate-decision/1"):
        raise ReadFailed("RATE_DECISION_UNOBSERVED:SHAPE")
    try:
        observed_source = json.dumps(result["source"], sort_keys=True, separators=(",", ":"), allow_nan=False)
        original_source = json.dumps(original, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ReadFailed("RATE_DECISION_SOURCE_UNOBSERVED") from error
    if observed_source != original_source:
        raise ReadFailed("RATE_DECISION_SOURCE_UNOBSERVED")
    if type(result["disposition"]) is not int or result["disposition"] not in (0, 1, 2):
        raise ReadFailed("RATE_DECISION_DISPOSITION_UNOBSERVED")
    if type(result["native"]) is not dict or not result["native"]:
        raise ReadFailed("RATE_DECISION_RECEIPT_UNOBSERVED")
    return deepcopy(result)


def receive_budget(receiver, budget, required: int, retry: bool,
                   *, read_failure: str | None = None):
    """Acquire each named resource only until the owner returns an unserved row."""
    if type(required) is not int or required < 0 or type(retry) is not bool:
        raise ReadFailed("RATE_DECISION_INPUT_UNOBSERVED")
    if read_failure is not None or type(budget) is not dict or not budget \
            or any(type(name) is not str or not name for name in budget):
        rows = [(None, None)]
        read_failure = read_failure or "RATE_BUDGET_UNOBSERVED"
    else:
        rows = sorted(budget.items())
    for resource, value in rows:
        observed = (read_failure is None and type(value) is dict
                    and type(value.get("remaining")) is int and value["remaining"] >= 0)
        source = {"observed": observed, "remaining": value["remaining"] if observed else 0,
                  "required": required, "retry": retry, "resource": resource,
                  "budget": deepcopy(budget),
                  "read_failure": None if observed else read_failure or "RATE_BUDGET_UNOBSERVED"}
        result = receive(receiver, source)
        yield result
        if result["disposition"] != 0:
            break
