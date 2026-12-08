"""The actual state and receipt owners use the supplied document source."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from svrf.admission_attempt import AdmissionAttempt, _decode_progress, _digest
from svrf.cli import status, why
from svrf.config import Config, from_dict
from svrf.daemon import Daemon
from svrf.dashboard import load_receipts
from svrf.documents import Documents
from svrf.errors import ReadFailed
from svrf.train import Train


class SourceInterface(unittest.TestCase):
    def test_configuration_names_the_original_source_file(self):
        config = from_dict({"repo": "example/project", "document_source": "reader.py",
                            "gate": {"commands": ["true"]}}, root=Path("/configuration"))
        self.assertEqual(config.document_source, Path("/configuration/reader.py"))

    def test_missing_functions_refuse_before_any_state_write(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "reader.py"
            path.write_text("encode = None\nread = None\n")
            with self.assertRaisesRegex(ValueError, "DOCUMENT_SOURCE_INTERFACE"):
                Documents(path)
            self.assertEqual(sorted(p.name for p in Path(work).iterdir()), ["reader.py"])

    def test_default_json_spelling_is_unchanged(self):
        value = {"second": [1, None], "first": True}
        documents = Documents()
        self.assertEqual(documents.bytes(value),
                         (json.dumps(value, indent=1, sort_keys=True) + "\n").encode())
        self.assertEqual(documents.bytes(value, indent=None),
                         (json.dumps(value, sort_keys=True) + "\n").encode())


    def test_dashboard_present_malformed_configuration_is_not_absence(self):
        from svrf import cli
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            config = root / "svrf.toml"
            config.write_text("[broken")
            receipts = root / "receipts"
            receipts.mkdir()
            with self.assertRaises(ValueError):
                cli.main(["--config", str(config), "dashboard", "--receipts", str(receipts),
                          "--out", str(root / "site")])
            self.assertFalse((root / "site" / "index.html").exists())

    def test_dashboard_broken_configuration_link_is_not_absence(self):
        from svrf import cli
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            config = root / "svrf.toml"
            config.symlink_to(root / "missing.toml")
            receipts = root / "receipts"
            receipts.mkdir()
            with self.assertRaises(FileNotFoundError):
                cli.main(["--config", str(config), "dashboard", "--receipts", str(receipts),
                          "--out", str(root / "site")])
            self.assertFalse((root / "site" / "index.html").exists())


@unittest.skipUnless(os.environ.get("SVRF_TEST_DOCUMENT_SOURCE"), "requires the original supplied document source")
class OriginalDocuments(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.root = Path(self.work.name)
        self.source = Path(os.environ["SVRF_TEST_DOCUMENT_SOURCE"]).resolve()
        self.documents = Documents(self.source)

    def tearDown(self):
        self.work.cleanup()

    def owner(self, root=None):
        root = root or self.root
        return Daemon(None, None, None, None, state_dir=root, receipts=root / "receipts",
                      documents=self.documents, clock=lambda: 100.0)

    def test_state_writer_cold_reader_cli_and_held_view_share_the_original_fields(self):
        original = {"schema_version": "svrf.state/1", "held": {
            "7": {"head": "a" * 40, "reason": "GATE_RED", "watch": ["source.py"],
                  "failing": ["FAILED tests/test_source.py"], "at": "20261208T000000Z"}},
            "waiting_since": {"7": 5.0}}
        legacy = self.root / "state.json"
        legacy.write_bytes((json.dumps(original, sort_keys=True) + "\n").encode())
        history = legacy.read_bytes()
        owner = self.owner()
        state = owner.load_state()
        owner.save(state, {"at": "20261208T000100Z", "tick": "DONE"})
        formed = self.root / "state.nym"
        self.assertEqual(owner.state_path, formed)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(formed.read_bytes())
        restored = self.owner().load_state()
        self.assertEqual(restored["held"], original["held"])
        self.assertEqual(restored["waiting_since"], original["waiting_since"])
        self.assertEqual(legacy.read_bytes(), history)
        self.assertEqual(restored["document_source"]["sha256"],
                         hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(self.documents.read((self.root / "held.nym").read_bytes())["held"][0]["number"], 7)
        config = Config("example/project", state_dir=self.root, document_source=self.source)
        self.assertEqual(status(config)["held"][0]["number"], 7)
        self.assertEqual(why(config, 7)["reason"], "GATE_RED")

    def test_malformed_new_state_never_falls_back_to_retained_json(self):
        (self.root / "state.json").write_text(json.dumps({"schema_version": "svrf.state/1", "held": {}}))
        (self.root / "state.nym").write_text("((")
        with self.assertRaisesRegex(ReadFailed, "STATE_DOCUMENT_UNOBSERVED"):
            self.owner().load_state()
        with self.assertRaisesRegex(ValueError, "DOCUMENT_SOURCE_REQUIRED"):
            Documents().selected(self.root / "state.json")
        config = Config("example/project", state_dir=self.root, document_source=self.source)
        self.assertIn("STATE_DOCUMENT_UNOBSERVED", status(config)["state_read_failure"])
        self.assertEqual(why(config, 7)["state"], "UNOBSERVED")
        with self.assertRaisesRegex(ValueError, "DOCUMENT_SOURCE_REQUIRED"):
            status(Config("example/project", state_dir=self.root))
        (self.root / "state.nym").unlink()
        (self.root / "state.nym").symlink_to(self.root / "absent.nym")
        with self.assertRaisesRegex(ReadFailed, "STATE_DOCUMENT_UNOBSERVED"):
            self.owner().load_state()

    def test_train_receipt_keeps_its_exact_saved_bytes_and_original_event_path(self):
        received = []
        train = Train(None, SimpleNamespace(calls={}), None, receipts=self.root / "receipts",
                      documents=self.documents, clock=lambda: 100.0,
                      on_receipt=lambda value, path, digest: received.append((value, path, digest)))
        train.receipt["gates"] = [{"family": 0, "green": False, "prs": [7]}]
        train._save()
        self.assertEqual(train.path.suffix, ".nym")
        original = train.path.read_bytes()
        self.assertEqual(self.documents.read(original), train.receipt)
        self.assertEqual(received[0][1].read_bytes(), original)
        self.assertEqual(received[0][2], hashlib.sha256(original).hexdigest())
        values, skipped = load_receipts(train.path.parent, self.documents)
        self.assertEqual((values, skipped), ([train.receipt], 0))
        train.receipt["finished"] = "20261208T000200Z"
        train._save()
        self.assertEqual(received[0][1].read_bytes(), original)

    def test_dashboard_cli_reads_the_original_receipt_with_its_present_configuration(self):
        from svrf import cli
        train = Train(None, SimpleNamespace(calls={}), None, receipts=self.root / "receipts",
                      documents=self.documents, clock=lambda: 100.0)
        train._save()
        saved = train.path.read_bytes()
        config = self.root / "svrf.toml"
        config.write_text('repo = "example/project"\n' +
                          "document_source = " + json.dumps(str(self.source)) +
                          '\n[gate]\ncommands = ["true"]\n')
        with patch("sys.stdout", io.StringIO()):
            code = cli.main(["--config", str(config), "dashboard", "--receipts", str(train.path.parent),
                             "--out", str(self.root / "site")])
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "site" / "index.html").is_file())
        self.assertEqual(train.path.read_bytes(), saved)
        self.assertIn('"rounds":1', (self.root / "site" / "index.html").read_text().replace(" ", ""))

    def test_attempt_terminal_return_copies_the_exact_document(self):
        line = self.root / "line"
        line.mkdir()
        with patch.dict(os.environ, {"SVRF_LINE_ROOT": str(line)}):
            attempt = AdmissionAttempt(self.root, 7, "a" * 40, "b" * 40,
                                       documents=self.documents, clock=lambda: 100.0)
            result = attempt.run(lambda: ({"verdict": "MERGEABLE"}, None, 0.1))
        self.assertEqual(result[0]["verdict"], "MERGEABLE")
        self.assertEqual(attempt.path.suffix, ".nym")
        saved = self.documents.read(attempt.path.read_bytes())
        self.assertEqual(saved["terminal_disposition"], "ADMITTED")
        returned = line / "lines" / "train" / "attempts" / "pr7" / ("a" * 40) / attempt.path.name
        self.assertEqual(returned.read_bytes(), attempt.path.read_bytes())


    def test_public_receipt_export_reads_both_documents_and_keeps_its_allow_list(self):
        import importlib.util
        source = Path(__file__).resolve().parents[1] / "demo/anonymize_receipts.py"
        spec = importlib.util.spec_from_file_location("document_sample_export", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        receipts = self.root / "input"
        receipts.mkdir()
        value = {"started": "20261208T000000Z", "requested": [700],
                 "prs": {"700": {"number": 700, "title": "private text", "head_ref": "private"}},
                 "document_source": self.documents.identity}
        (receipts / "train-1.json").write_text(json.dumps(value))
        (receipts / "train-2.nym").write_bytes(self.documents.bytes(value))
        out = self.root / "public"
        self.assertEqual(module.main([str(receipts), str(out), "--document-source", str(self.source)]), 0)
        files = sorted(out.glob("*.json"))
        self.assertEqual(len(files), 2)
        values = [json.loads(path.read_bytes()) for path in files]
        self.assertEqual(values[0], values[1])
        self.assertEqual(values[0]["requested"], [101])
        for path in files:
            self.assertNotIn("private text", path.read_text())
            self.assertNotIn("document_source", path.read_text())


    def test_original_progress_chain_accepts_mixed_documents_without_rewriting_history(self):
        first = {"schema": "progress/1", "kind": "begin", "sequence": 0, "previous": None,
                 "wall": 1.0, "monotonic": 1.0, "pid": 1, "lane": "one", "pr": 7,
                 "head": "a" * 40, "base": "b" * 40, "owner": {}}
        first["digest"] = _digest(first)
        last = {"schema": "progress/1", "kind": "terminal", "sequence": 1,
                "previous": first["digest"], "wall": 2.0, "monotonic": 2.0,
                "pid": 1, "lane": "one", "disposition": "ADMITTED", "exit": 0}
        last["digest"] = _digest(last)
        history = (json.dumps(first, sort_keys=True) + "\n").encode()
        chain = history + self.documents.bytes(last) + b"\n"
        self.assertEqual(_decode_progress(chain, self.documents), [first, last])
        self.assertTrue(chain.startswith(history))
        changed = dict(last, exit=1)
        with self.assertRaisesRegex(ValueError, "PROGRESS_DIGEST_MISMATCH"):
            _decode_progress(history + self.documents.bytes(changed) + b"\n", self.documents)


if __name__ == "__main__":
    unittest.main()
