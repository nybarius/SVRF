# A source for stored documents

The optional top-level configuration key `document_source` names a trusted Python
source file with two functions:

- `encode(value, *, default=None, sort_keys=False)` returns document text.
- `read(bytes)` returns the document's value or raises `ValueError`.

The train loads the functions from the exact bytes it reads once. It records that
source's resolved path, SHA-256 and byte count in each new state, receipt and
attempt record. The module is supplied by the deployment; SVRF does not contain a
second implementation of its encoding or reader. The source executes with the same
permissions as the train, like an existing configured demand driver.

With a source selected, the existing state owner writes `state.nym` and `held.nym`;
the existing receipt and attempt owners write `.nym` records. Writes retain their
original temporary-file, replacement, locking and terminal sync behavior. A
terminal line return copies the exact original record bytes with the same suffix.

Readers prefer the new state file when present. A retained `state.json` is read
when no new state exists, and the first new save leaves those legacy bytes intact.
A malformed new document does not fall back to legacy state. The CLI's `status`,
`why` and MCP views use the same source and existing decision functions. Dashboard
reads take `--document-source`, or the source in an explicit `--config` file.

Existing progress paths keep their names. Each complete line is read through the
same source, allowing old and new encodings in one append-only chain. Original
chain signatures and physical read grants remain unchanged.

Without `document_source`, current JSON writes and reads retain their original
spelling. A new state document without its source is an explicit missing-source
error.

The original source can be supplied to the executable controls:

```sh
SVRF_TEST_DOCUMENT_SOURCE=/absolute/path/document.py \
  python -m unittest discover -s tests -p test_document_source.py -v
```

Those controls exercise the actual state writer, cold state read, CLI views,
receipt retention, terminal attempt return and mixed progress chain. They do not
substitute a sample parser for the supplied implementation.

The sample exporter accepts the same `--document-source` path and reads both saved formats through `Documents`. Its existing allow list still owns which fields reach the public JSON samples; source metadata and private fields are not copied.
