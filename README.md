# QuietDocIndex

**Find words in a folder of notes, without uploading your documents.**

QuietDocIndex is a small, zero-runtime-dependency Python command-line tool.
It builds a SQLite FTS5 full-text index of UTF-8 plain text and Markdown files
and lets you search it without an internet connection. The index is explicit:
you choose both the directory to read and where the database lives.

## Quick start

Requires Python 3.10+ with SQLite FTS5 support. Most standard Python
distributions include FTS5. From a checkout:

```sh
python -m pip install .
quietdoc --db ./notes.sqlite index ./examples
quietdoc --db ./notes.sqlite search "market outlook"
quietdoc --db ./notes.sqlite status
```

The bundled `examples/` documents are fictional demonstrations, not private
or third-party source material. The second command returns the relative path
and a short highlighted snippet as JSON, for example:

```json
[
  {
    "path": "market-notes.md",
    "snippet": "# Sample market notes\nThe [market outlook] is fictional.\n"
  }
]
```

The exact snippet depends on the SQLite tokenizer. No files are uploaded,
there is no account, and no runtime API or model.

### Commands

All commands use an explicit database path (the parent directory must already
exist). The `--db` option comes before the command.

| Command | Description |
|---|---|
| `quietdoc --db notes.sqlite index ./notes` | Create or refresh an index for one directory. |
| `quietdoc --db notes.sqlite index ./notes --max-file-bytes 500000` | Refresh with a smaller per-file cap. |
| `quietdoc --db notes.sqlite search "coffee shop" --limit 10` | Search a literal phrase; return up to ten snippets. |
| `quietdoc --db notes.sqlite status` | Report canonical root, document count and source bytes. |
| `quietdoc --db notes.sqlite reset --yes` | Clear searchable content; keep root binding and source files. |

Use `python -m quietdocindex` if the script entrypoint is not on your PATH.
Use `quietdoc --help` or `quietdoc --db notes.sqlite index --help` for options.

## Index behavior

- Recursively reads `.txt`, `.md` and `.markdown` (case-insensitive extension).
  Files must be UTF-8, optionally with BOM. Dot-prefixed files/directories and
  native Windows or BSD/macOS hidden attributes are excluded, as are symlinks,
  Windows reparse points and special files. The database and
  its journal sidecars are excluded even if placed inside the indexed root.
- Default file cap is 2 MiB; allowed limits are 1 byte to 16 MiB. Files are
  read with a hard cap and skipped if binary, invalid UTF-8 or too large.
  Nesting deeper than 64 directories fails the refresh rather than silently
  creating an incomplete index. Unreadable/unstable files also fail safely.
- Refresh hashes each eligible file using SHA-256; unchanged files are not
  rewritten in FTS5. Changed and new files are indexed, and deleted or now
  ineligible files are removed. Hashing rereads eligible content instead
  of trusting timestamps, which can be preserved by other applications.
- An index is bound to the canonical root directory. Reuse the same root
  or choose a new database path. A refresh is one transaction: a scan error
  rolls back all changes. Indexing does not modify source files.
- Search uses SQLite's Unicode tokenizer and case/accent-insensitive token
  phrase matching. The whole query is safely quoted as one phrase; FTS
  operators, SQL syntax and wildcard punctuation are never interpreted as
  query instructions. Punctuation is tokenizer-delimited, so this is not
  byte-exact substring search. Results are ranked by BM25, then relative
  path for deterministic ties. The bracketed snippet uses at most 24 tokens.
  JSON encodes Unicode in a transport-safe way.
- Real-world index size and speed depend on the number and length of documents;
  the scanner keeps one bounded file at a time plus directory entries and
  file metadata, not an entire workspace's contents in memory.

## Privacy and limitations

QuietDocIndex runs entirely locally and does not contact network services.
**The SQLite index itself contains searchable copies of your documents.**
Treat it as sensitive. Newly created POSIX index files use permission mode
0600 (subject to the host filesystem); existing permissions and Windows ACLs
are not changed. Store your index in a directory you control.

No encryption, OCR, PDF/Office extraction, semantic search, monitoring daemon,
cloud sync or access-control service is implemented. The index does not
perform secure forensic erasure: deleted/reset content can remain in old
database pages, journals, filesystem history and backups. Secure handling
of the database file and its backups is the user's responsibility.

On supported POSIX systems, traversal opens descendants relative to directory
descriptors using no-follow flags. Other platforms use path and reparse-point
checks; these do not defend against an adversarial process replacing parent
directories concurrently. Only index trusted local directories and keep the
database parent under your control. A refresh detects files changing during
the read, but cannot provide a snapshot across a whole live filesystem.
Hard links are ordinary files; filesystem mount points are not excluded.

See [SECURITY.md](SECURITY.md) for responsible disclosure.

## Development

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python -m pip wheel --no-deps --wheel-dir dist .
```

Unit and integration tests create synthetic files in temporary directories,
run the real CLI, and exercise SQLite. The CI workflow is configured for Linux, Windows and macOS. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).
