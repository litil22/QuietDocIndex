# Changelog

## Unreleased

- Exclude native hidden files and directories on Windows and BSD/macOS, in addition to dot-prefixed names. Refresh removes newly hidden entries.

## 0.1.0

- Offline SQLite FTS5 search for UTF-8 plain text and Markdown.
- Recursive, bounded workspace scans with symlink exclusions and SHA-256-based incremental updates.
- Explicit index, search, status and confirmed reset CLI commands.
- Deterministic JSON results and literal phrase queries.
- Synthetic integration tests and package CI configuration.
