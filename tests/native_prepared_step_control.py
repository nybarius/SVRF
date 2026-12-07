"""Exercise the original train caller against native Git and its Canon comparison."""
import argparse
import ast
import dataclasses
import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path


def emit(name, value):
    print(name + " " + json.dumps(value, sort_keys=True), flush=True)


def source_owner(source):
    namespace = dict(globals(), dataclass=dataclasses.dataclass, field=dataclasses.field,
                     Path=Path, subprocess=subprocess, threading=threading)
    import os
    from typing import Callable
    namespace.update(os=os, Callable=Callable)

    def unread(*args, **kwargs):
        raise AssertionError("UNREAD_DEPENDENCY_IN_PROJECTION")

    class ReadFailed(RuntimeError):
        def __init__(self, reason):
            super().__init__(reason)
            self.reason = reason

    namespace.update(ReadFailed=ReadFailed, redact=unread,
                     is_base_payload_id=unread, union_attributes=unread,
                     reason_class=lambda reason: ":".join(reason.split(":")[:2]))
    identities = {}
    for filename in ("git.py", "train.py"):
        raw = (source / filename).read_bytes()
        identities[filename] = hashlib.sha1(
            b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        tree = ast.parse(raw, filename=str(source / filename))
        if filename == "git.py":
            selected = [node for node in tree.body
                        if (isinstance(node, ast.ImportFrom) and node.module == "__future__")
                        or (isinstance(node, (ast.FunctionDef, ast.ClassDef))
                            and node.name in ("Step", "_never", "RealGit"))]
        else:
            owner = next(node for node in tree.body
                         if isinstance(node, ast.ClassDef) and node.name == "Train")
            owner.body = [node for node in owner.body if isinstance(node, ast.FunctionDef)
                          and node.name in ("_native_tree_required", "merge_step")]
            selected = [owner]
        exec(compile(ast.Module(body=selected, type_ignores=[]),
                     str(source / filename), "exec"), namespace)
    return namespace, identities


def run(args):
    assert not args.work.exists(), "FRESH_NATIVE_CONTROL_WORK_REQUIRED"
    args.work.mkdir()
    logs = args.work / "native-calls"
    logs.mkdir()
    spec = importlib.util.spec_from_file_location("original_lake_transport", args.transport)
    transport = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(transport)
    native = transport.Native(args.native, args.work / "memory", logs)
    namespace, identities = source_owner(args.consumer)
    assert identities == json.loads(args.expected_blobs.read_text()), identities
    repo = args.work / "repository"
    repo.mkdir()

    def git(*arguments):
        return subprocess.check_output(["git", "-C", str(repo), *arguments],
                                       stderr=subprocess.PIPE, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "MADARA native landing control")
    git("config", "user.email", "madara-native-landing@example.invalid")
    (repo / "common").write_text("common\n")
    git("add", ".")
    git("commit", "-qm", "common input")
    common = git("rev-parse", "HEAD")
    (repo / "acc-only").write_text("acc\n")
    git("add", ".")
    git("commit", "-qm", "accumulated side")
    acc = git("rev-parse", "HEAD")
    git("checkout", "-qb", "head", common)
    (repo / "head-only").write_text("head\n")
    git("add", ".")
    git("commit", "-qm", "head side")
    head = git("rev-parse", "HEAD")

    class ObservedGit(namespace["RealGit"]):
        def union_step(self, *arguments, **keywords):
            self.original_step = super().union_step(*arguments, **keywords)
            return self.original_step

    original_git = ObservedGit(repo)

    class Provider:
        def __init__(self):
            self.calls = []

        def propose(self, ours, theirs, **keywords):
            call = {"ours": ours, "theirs": theirs, "keywords": keywords}
            self.calls.append(call)
            scope = {"elapsed_millis": 30000, "output_bytes": 8000000,
                     "git_calls": 64, "call_output_bytes": 4000000,
                     "memory_bytes": 2147483648}
            try:
                merged = native.acquire(repo, "landing", "merge", {
                    **scope, "operation": "git-merge-tree", "attributes": theirs,
                    "ours": ours, "theirs": theirs, "scratch_file_bytes": 268435456,
                    "resident_memory_bytes": 1073741824, "termination_millis": 1000,
                })
                call["native_merge"] = merged
                prepared = native.acquire(repo, "landing", "prepared", {
                    **scope, "operation": "git-tree-read", "commit_reading": "bodies",
                    "base": keywords.get("prepared_commit"), "paths": "",
                })
                call["native_prepared"] = prepared
                method = "control/landing/LANDING.nym"
                request = "control/landing/landing.json"
                transport.write(repo, method, args.program.read_text())

                def selected(read, pointer):
                    return {"source": "instrument-" + read["row"]["instrument"].removeprefix("sha256:"),
                            "task": read["task"], "pointer": "/result/observation/value/" + pointer}

                transport.write(repo, request, json.dumps({
                    "path": method, "input": "named", "bindings": {
                        "mc_left_0_0": selected(merged, "merge/tree/oid"),
                        "mc_left_1_0": selected(prepared, "revisions/base/tree"),
                    },
                }, sort_keys=True) + "\n")
                staged = native.call("project/stage", {"paths": [method, request], "request": request})
                compared = native.call("project/observe-construction", {
                    "task": staged["task"], "request": request, "response": "outputs",
                })
                call["native_comparison"] = compared
                answer = compared["result"]["outputs"]["mc_eq_left_0_1_0"]
                if answer is not True:
                    return None, "NATIVE_CANON_LANDING_DISAGREES"
                return merged["observed"]["value"]["merge"]["tree"]["oid"], None
            except Exception as error:
                call["failure"] = {"type": type(error).__name__, "message": str(error)}
                raise

    provider = Provider()
    consumer = namespace["Train"].__new__(namespace["Train"])
    consumer.git, consumer.tree_provider = original_git, provider
    consumer.lock = threading.Lock()
    consumer.receipt = {"tree_provider": {"consulted": 0, "reasons": {}}}
    step, record = consumer.merge_step(acc, head, "original prepared step", native_required=True)
    actual = original_git.original_step
    assert actual.status == "CLEAN" and actual.commit not in (head, acc)
    assert git("rev-list", "--parents", "-n", "1", actual.commit).split()[1:] == [head, acc]
    result = {"source_blobs": identities, "native": str(args.native),
              "native_sha256": hashlib.sha256(args.native.read_bytes()).hexdigest(),
              "original_step": dataclasses.asdict(actual), "returned_step": dataclasses.asdict(step),
              "consumer_record": record, "provider_calls": provider.calls}
    (args.work / "receipt.json").write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
    emit("NATIVE_LANDING_CONSUMER", {"source_blobs": identities,
         "prepared_commit": actual.commit, "returned_status": step.status,
         "reason": step.reason, "native_merge_observed": "native_merge" in provider.calls[0],
         "native_prepared_observed": "native_prepared" in provider.calls[0],
         "native_comparison_observed": "native_comparison" in provider.calls[0]})
    assert step.status == "CLEAN", "NATIVE_PREPARED_STEP_INPUT_UNOBSERVED"
    assert provider.calls[0]["keywords"]["prepared_commit"] == actual.commit
    assert provider.calls[0]["native_prepared"]["observed"]["value"]["revisions"]["base"]["commit"] == actual.commit
    assert provider.calls[0]["native_comparison"]["result"]["outputs"]["mc_eq_left_0_1_0"] is True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("native", "transport", "consumer", "expected-blobs", "program", "work"):
        parser.add_argument("--" + name, type=Path, required=True)
    run(parser.parse_args())
