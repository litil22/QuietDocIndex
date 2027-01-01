"""Bounded document discovery and transactional SQLite FTS5 indexing."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

APP_ID = 0x51444958  # QDIX
SCHEMA_VERSION = 1
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
MAX_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 64
SUFFIXES = {".txt", ".md", ".markdown"}


class IndexErrorInfo(Exception):
    """An expected indexing or configuration failure."""


def canonical_root(value: Path) -> Path:
    root = value.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise IndexErrorInfo(f"Not a directory: {root}")
    return root


def _database_path(value: Path) -> Path:
    # Resolve the parent, but do not silently follow a database symlink.
    value = value.expanduser()
    if value.is_symlink():
        raise IndexErrorInfo("Database path must not be a symbolic link.")
    parent = value.parent.resolve(strict=True)
    result = parent / value.name
    if result.exists() and not result.is_file():
        raise IndexErrorInfo("Database path must be a regular file.")
    if result.exists() and _reparse(result.stat(follow_symlinks=False)):
        raise IndexErrorInfo("Database must not be a reparse point.")
    return result


def _reparse(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _hidden_attributes(st: os.stat_result) -> bool:
    """Recognize native hidden attributes in addition to dot-prefixed names."""
    return bool(
        getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)
        or getattr(st, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0x8000)
    )


@contextmanager
def database(path: Path, *, create: bool = False, write: bool = False) -> Iterator[sqlite3.Connection]:
    path = _database_path(path)
    if not create and not path.is_file():
        raise IndexErrorInfo("Index does not exist. Run index first.")
    if create and not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        except FileExistsError:
            pass  # Another local process may have initialized the index first.
        path = _database_path(path)
    uri = path.as_uri() + ("?mode=rw" if create or write else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN IMMEDIATE" if create or write else "BEGIN")
        app = conn.execute("PRAGMA application_id").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if app == 0 and create:
            objects = conn.execute(
                "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            if objects or version:
                raise IndexErrorInfo("Refusing to initialize an existing non-QuietDocIndex database.")
            conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL,"
                " digest TEXT NOT NULL, size INTEGER NOT NULL)"
            )
            try:
                conn.execute("CREATE VIRTUAL TABLE docs USING fts5(body, tokenize='unicode61 remove_diacritics 2')")
            except sqlite3.OperationalError as exc:
                raise IndexErrorInfo("SQLite FTS5 is required; use a Python build with FTS5 enabled.") from exc
            conn.execute(f"PRAGMA application_id={APP_ID}")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif app != APP_ID or version != SCHEMA_VERSION:
            raise IndexErrorInfo("Not a supported QuietDocIndex database.")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _excluded(name: str, relative: Path, excluded: set[Path]) -> bool:
    return name.startswith(".") or relative in excluded


def _read_file(fd: int, max_bytes: int) -> tuple[str, bytes | None]:
    # Read at most one byte beyond the limit; a growing file cannot allocate unbounded memory.
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or _reparse(before):
            return "unsupported", None
        if before.st_size > max_bytes:
            return "too_large", None
        data = stream.read(max_bytes + 1)
        after = os.fstat(stream.fileno())
    if len(data) > max_bytes:
        return "too_large", None
    def fingerprint(info: os.stat_result) -> tuple[int, int, int, int, int]:
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    if fingerprint(before) != fingerprint(after):
        raise IndexErrorInfo("A file changed during scanning; rerun the indexing command.")
    if b"\0" in data:
        return "binary", None
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "invalid_utf8", None
    return "ok", data


def _walk_fd(
    fd: int, relative: Path, excluded: set[Path], max_bytes: int, depth: int
) -> Iterator[tuple[str, str, bytes | None]]:
    if depth > MAX_DEPTH:
        raise IndexErrorInfo(f"Directory depth exceeds {MAX_DEPTH}; narrow the root.")
    with os.scandir(fd) as scan:
        entries = sorted(scan, key=lambda item: item.name)
    for entry in entries:
        rel = relative / entry.name
        if _excluded(entry.name, rel, excluded):
            continue
        # BSD/macOS exposes native hidden flags; avoid extra stat calls on
        # POSIX systems that do not provide them.
        if hasattr(os.stat_result, "st_flags") and _hidden_attributes(entry.stat(follow_symlinks=False)):
            continue
        try:
            entry.name.encode("utf-8")
        except UnicodeEncodeError:
            yield rel.as_posix(), "invalid_path", None
            continue
        if entry.is_symlink():
            yield rel.as_posix(), "symlink", None
            continue
        if entry.is_dir(follow_symlinks=False):
            child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                yield from _walk_fd(child, rel, excluded, max_bytes, depth + 1)
            finally:
                os.close(child)
            continue
        if rel.suffix.lower() not in SUFFIXES:
            continue
        if not entry.is_file(follow_symlinks=False):
            yield rel.as_posix(), "unsupported", None
            continue
        child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        result, data = _read_file(child, max_bytes)
        yield rel.as_posix(), result, data


def _walk_path(
    root: Path, relative: Path, excluded: set[Path], max_bytes: int, depth: int
) -> Iterator[tuple[str, str, bytes | None]]:
    # Portable fallback: refuse symlinks/reparse points and re-check resolved location.
    # This cannot prevent concurrent path replacement by an adversarial local process.
    if depth > MAX_DEPTH:
        raise IndexErrorInfo(f"Directory depth exceeds {MAX_DEPTH}; narrow the root.")
    directory = root / relative
    if directory.resolve(strict=True) != directory:
        raise IndexErrorInfo(f"Directory changed while scanning: {relative}")
    with os.scandir(directory) as scan:
        entries = sorted(scan, key=lambda item: item.name)
    for entry in entries:
        rel = relative / entry.name
        if _excluded(entry.name, rel, excluded):
            continue
        try:
            entry.name.encode("utf-8")
        except UnicodeEncodeError:
            yield rel.as_posix(), "invalid_path", None
            continue
        target = root / rel
        # On Windows, DirEntry.stat() has zero st_dev/st_ino. A fresh path
        # stat supplies the identity that can be compared with the descriptor.
        info = target.stat(follow_symlinks=False)
        if _hidden_attributes(info):
            continue
        if stat.S_ISLNK(info.st_mode) or _reparse(info):
            yield rel.as_posix(), "symlink", None
            continue
        if stat.S_ISDIR(info.st_mode):
            yield from _walk_path(root, rel, excluded, max_bytes, depth + 1)
            continue
        if rel.suffix.lower() not in SUFFIXES:
            continue
        if not stat.S_ISREG(info.st_mode):
            yield rel.as_posix(), "unsupported", None
            continue
        if target.resolve(strict=True) != target:
            raise IndexErrorInfo(f"File changed while scanning: {rel}")
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            current = target.stat(follow_symlinks=False)
            opened = os.fstat(fd)
            if (
                not stat.S_ISREG(current.st_mode)
                or not stat.S_ISREG(opened.st_mode)
                or _reparse(current)
                or _reparse(opened)
                or not os.path.samestat(info, opened)
                or not os.path.samestat(current, opened)
            ):
                raise IndexErrorInfo(f"File changed while scanning: {rel}")
        except BaseException:
            os.close(fd)
            raise
        result, data = _read_file(fd, max_bytes)
        yield rel.as_posix(), result, data


def scan(root: Path, db_path: Path, max_bytes: int) -> Iterator[tuple[str, str, bytes | None]]:
    if not 1 <= max_bytes <= MAX_BYTES:
        raise IndexErrorInfo(f"max-file-bytes must be between 1 and {MAX_BYTES}.")
    excluded = set()
    for candidate in [db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm"), Path(str(db_path) + "-journal")]:
        try:
            excluded.add(candidate.relative_to(root))
        except ValueError:
            pass
    if os.name == "posix" and hasattr(os, "O_NOFOLLOW") and os.scandir in os.supports_fd:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield from _walk_fd(root_fd, Path(), excluded, max_bytes, 0)
        finally:
            os.close(root_fd)
    else:
        yield from _walk_path(root, Path(), excluded, max_bytes, 0)


def index_directory(root_value: Path, db_value: Path, max_bytes: int = DEFAULT_MAX_BYTES) -> dict:
    root = canonical_root(root_value)
    db_path = _database_path(db_value)
    if not 1 <= max_bytes <= MAX_BYTES:
        raise IndexErrorInfo(f"max-file-bytes must be between 1 and {MAX_BYTES}.")
    counts: dict[str, int] = {"added": 0, "updated": 0, "unchanged": 0, "removed": 0}
    skipped: dict[str, int] = {}
    with database(db_path, create=True) as conn:
        bound = conn.execute("SELECT value FROM metadata WHERE key='root'").fetchone()
        if bound is not None and bound[0] != str(root):
            raise IndexErrorInfo("This index belongs to a different root; use another database.")
        conn.execute("INSERT OR IGNORE INTO metadata VALUES ('root', ?)", (str(root),))
        existing = {
            row["path"]: (row["id"], row["digest"])
            for row in conn.execute("SELECT id, path, digest FROM files")
        }
        for name, reason, data in scan(root, db_path, max_bytes):
            if data is None:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            digest = hashlib.sha256(data).hexdigest()
            previous = existing.pop(name, None)
            if previous is not None and previous[1] == digest:
                counts["unchanged"] += 1
                continue
            body = data.decode("utf-8-sig")
            if previous is None:
                rowid = conn.execute(
                    "INSERT INTO files(path, digest, size) VALUES (?, ?, ?)", (name, digest, len(data))
                ).lastrowid
                counts["added"] += 1
            else:
                rowid = previous[0]
                conn.execute("UPDATE files SET digest=?, size=? WHERE id=?", (digest, len(data), rowid))
                conn.execute("DELETE FROM docs WHERE rowid=?", (rowid,))
                counts["updated"] += 1
            conn.execute("INSERT INTO docs(rowid, body) VALUES (?, ?)", (rowid, body))
        for rowid, _ in existing.values():
            conn.execute("DELETE FROM docs WHERE rowid=?", (rowid,))
            conn.execute("DELETE FROM files WHERE id=?", (rowid,))
            counts["removed"] += 1
        conn.execute("INSERT OR REPLACE INTO metadata VALUES ('max_file_bytes', ?)", (str(max_bytes),))
    return {"root": str(root), **counts, "skipped": dict(sorted(skipped.items()))}


def search(db_value: Path, query: str, limit: int = 20) -> list[dict]:
    if not 1 <= limit <= 1000:
        raise IndexErrorInfo("limit must be between 1 and 1000.")
    if not query.strip() or len(query) > 1024 or "\0" in query:
        raise IndexErrorInfo("Enter a non-empty query of at most 1024 characters without NUL.")
    # One quoted FTS phrase: reserved operators, wildcards and quotes cannot become syntax.
    literal = '"' + query.replace('"', '""') + '"'
    with database(db_value) as conn:
        return [
            {"path": row["path"], "snippet": row["snippet"]}
            for row in conn.execute(
                "SELECT files.path, snippet(docs, 0, '[', ']', ' … ', 24) AS snippet"
                " FROM docs JOIN files ON files.id=docs.rowid WHERE docs MATCH ?"
                " ORDER BY bm25(docs), files.path COLLATE BINARY LIMIT ?",
                (literal, limit),
            )
        ]


def status(db_value: Path) -> dict:
    with database(db_value) as conn:
        values = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM metadata")}
        row = conn.execute("SELECT count(*) AS documents, coalesce(sum(size), 0) AS source_bytes FROM files").fetchone()
        return {
            "root": values.get("root"),
            "documents": row["documents"],
            "source_bytes": row["source_bytes"],
            "max_file_bytes": int(values["max_file_bytes"]) if "max_file_bytes" in values else None,
        }


def reset(db_value: Path) -> int:
    with database(db_value, write=True) as conn:
        count = conn.execute("SELECT count(*) FROM files").fetchone()[0]
        conn.execute("DELETE FROM docs")
        conn.execute("DELETE FROM files")
        # Retain the root binding. No source file is ever removed.
    return count
