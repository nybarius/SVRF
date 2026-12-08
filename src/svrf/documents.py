"""Read and write train documents through one configured source module."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import ModuleType


class Documents:
    """The loaded encode/read functions and the exact source they were loaded from."""

    def __init__(self, source: Path | None = None):
        self.identity = None
        self._encode = self._read = None
        if source is not None:
            path = Path(source).expanduser().resolve(strict=True)
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            module = ModuleType("_svrf_document_" + digest)
            module.__file__ = str(path)
            exec(compile(raw, str(path), "exec"), module.__dict__)
            encode, read = getattr(module, "encode", None), getattr(module, "read", None)
            if not callable(encode) or not callable(read):
                raise ValueError("DOCUMENT_SOURCE_INTERFACE")
            self._encode, self._read = encode, read
            self.identity = {"path": str(path), "sha256": digest, "bytes": len(raw)}

    @property
    def suffix(self) -> str:
        return ".nym" if self._encode is not None else ".json"

    def path(self, legacy: Path) -> Path:
        return legacy.with_suffix(self.suffix)

    def selected(self, legacy: Path) -> Path:
        formed = legacy.with_suffix(".nym")
        if formed.exists() or formed.is_symlink():
            if self._read is None:
                raise ValueError("DOCUMENT_SOURCE_REQUIRED:" + str(formed))
            return formed
        return legacy

    def read(self, raw: bytes):
        return self._read(raw) if self._read is not None else json.loads(raw)

    def bytes(self, value, *, default=None, indent=1) -> bytes:
        if self._encode is not None:
            text = self._encode(value, sort_keys=True, **({"default": default} if default is not None else {}))
            if not isinstance(text, str):
                raise ValueError("DOCUMENT_SOURCE_ENCODING")
            return text.encode("utf-8")
        return (json.dumps(value, indent=indent, sort_keys=True, default=default) + "\n").encode("utf-8")

    def bound(self, value: dict) -> dict:
        return {**value, "document_source": self.identity} if self.identity is not None else value

    def files(self, directory: Path, pattern="train-*") -> list[Path]:
        formed = list(directory.glob(pattern + ".nym"))
        if formed and self._read is None:
            raise ValueError("DOCUMENT_SOURCE_REQUIRED:" + str(formed[0]))
        return sorted([*directory.glob(pattern + ".json"), *formed])
