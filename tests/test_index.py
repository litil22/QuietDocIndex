"""Real filesystem and SQLite integration tests using synthetic documents only."""

import contextlib
import errno
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quietdocindex.cli import main
from quietdocindex.index import IndexErrorInfo, _walk_path, index_directory, reset, search, status


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.db = self.base / "index.sqlite"

    def put(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")
        return path

    def hits(self, text, limit=20):
        return [item["path"] for item in search(self.db, text, limit)]

    def test_recursive_and_unicode_search(self):
        self.put("notes/meeting.md", "# Plan\nCafé résumé\nभारत बाजार")
        self.put("Readme.TXT", "coffee cafe")
        self.put("ignore.pdf", "market")
        self.put("notes/中文.MARKDOWN", "日本語の検索")
        result = index_directory(self.root, self.db)
        self.assertEqual(result["added"], 3)
        self.assertEqual(self.hits("cafe resume"), ["notes/meeting.md"])
        self.assertEqual(self.hits("भारत बाजार"), ["notes/meeting.md"])
        self.assertEqual(self.hits("日本語の検索"), ["notes/中文.MARKDOWN"])
        self.assertEqual(self.hits("market"), [])
        self.assertIn("[Café résumé]", search(self.db, "cafe resume")[0]["snippet"])

    def test_utf8_bom_and_crlf(self):
        self.put("bom.md", b"\xef\xbb\xbfhello\r\nworld\r\n")
        index_directory(self.root, self.db)
        self.assertEqual(self.hits("hello world"), ["bom.md"])

    def test_incremental_update_delete_and_content_hash(self):
        a = self.put("a.txt", "alpha")
        self.put("b.md", "beta")
        index_directory(self.root, self.db)
        self.assertEqual(index_directory(self.root, self.db)["unchanged"], 2)
        original = a.stat()
        a.write_text("gamma", encoding="utf-8")
        os.utime(a, ns=(original.st_atime_ns, original.st_mtime_ns))
        (self.root / "b.md").unlink()
        self.put("c.txt", "delta")
        result = index_directory(self.root, self.db)
        self.assertEqual([result[key] for key in ("added", "updated", "removed")], [1, 1, 1])
        self.assertEqual(self.hits("alpha"), [])
        self.assertEqual(self.hits("beta"), [])
        self.assertEqual(self.hits("gamma"), ["a.txt"])
        self.assertEqual(status(self.db)["documents"], 2)

    def test_skip_invalid_large_binary_hidden_and_other_formats(self):
        self.put("valid.txt", "x" * 20)
        self.put("large.txt", "x" * 21)
        self.put("binary.md", b"text\0text")
        self.put("nonutf8.md", b"invalid\xff")
        self.put(".private/secret.md", "hidden secret")
        self.put(".hidden.txt", "hidden secret")
        self.put("unsupported.csv", "hidden secret")
        result = index_directory(self.root, self.db, 20)
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["skipped"], {"binary": 1, "invalid_utf8": 1, "too_large": 1})
        self.assertEqual(self.hits("hidden"), [])
        self.assertEqual(status(self.db)["source_bytes"], 20)

    def test_previous_valid_file_becoming_ineligible_is_removed(self):
        self.put("a.txt", "first")
        index_directory(self.root, self.db, 10)
        self.put("a.txt", b"binary\0")
        result = index_directory(self.root, self.db, 10)
        self.assertEqual(result["removed"], 1)
        self.assertEqual(result["skipped"], {"binary": 1})
        self.assertEqual(self.hits("first"), [])

    def test_symlinks_do_not_escape_root(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "private.md").write_text("outside secret", encoding="utf-8")
        self.put("a.md", "safe")
        try:
            (self.root / "leak.md").symlink_to(outside / "private.md")
            (self.root / "escape").symlink_to(outside, target_is_directory=True)
            (self.root / "loop").symlink_to(self.root, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("Symlink creation unavailable on this platform.")
        result = index_directory(self.root, self.db)
        self.assertEqual(result["skipped"].get("symlink"), 3)
        self.assertEqual(self.hits("outside"), [])
        self.assertEqual(self.hits("safe"), ["a.md"])

    def test_portable_scanner_ignores_link_and_binary(self):
        self.put("sub/notes.md", "hello")
        self.put("binary.txt", b"x\0")
        outside = self.base / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        try:
            (self.root / "link.md").symlink_to(outside)
        except (NotImplementedError, OSError):
            self.skipTest("Symlink creation unavailable on this platform.")
        rows = list(_walk_path(self.root.resolve(), Path(), set(), 100, 0))
        self.assertEqual(rows, [
            ("binary.txt", "binary", None),
            ("link.md", "symlink", None),
            ("sub/notes.md", "ok", b"hello"),
        ])

    def test_portable_scanner_excludes_windows_hidden_attributes(self):
        # Simulate FILE_ATTRIBUTE_HIDDEN with real synthetic files even on POSIX.
        hidden_file = self.put("not-dot.md", "hidden content").resolve()
        hidden_dir = self.put("hidden-directory/inside.md", "hidden child").parent.resolve()
        self.put("visible.md", "visible")
        real_stat = Path.stat

        class AttributeStat:
            st_file_attributes = stat.FILE_ATTRIBUTE_HIDDEN

            def __init__(self, actual):
                self.actual = actual

            def __getattr__(self, name):
                return getattr(self.actual, name)

        def hidden_stat(path, *args, **kwargs):
            actual = real_stat(path, *args, **kwargs)
            if path in (hidden_file, hidden_dir):
                return AttributeStat(actual)
            return actual

        with patch.object(Path, "stat", hidden_stat):
            rows = list(_walk_path(self.root.resolve(), Path(), set(), 100, 0))
        self.assertEqual(rows, [("visible.md", "ok", b"visible")])

    @unittest.skipUnless(os.name == "nt", "Windows hidden file attributes required")
    def test_real_windows_hidden_files_and_directories(self):
        hidden_file = self.put("not-dot.md", "hidden file")
        hidden_dir = self.put("hidden-dir/inside.md", "hidden child").parent
        self.put("visible.md", "visible")
        index_directory(self.root, self.db)
        self.assertEqual(status(self.db)["documents"], 3)
        for path in (hidden_file, hidden_dir):
            subprocess.run(["attrib", "+h", str(path)], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["attrib", "-h", str(path)], check=True, capture_output=True)
            self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
        result = index_directory(self.root, self.db)
        self.assertEqual(result["removed"], 2)
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(self.hits("hidden"), [])
        self.assertEqual(self.hits("visible"), ["visible.md"])

    @unittest.skipUnless(hasattr(os, "chflags") and hasattr(stat, "UF_HIDDEN"),
                         "BSD hidden file flags required")
    def test_real_bsd_hidden_files_and_directories(self):
        hidden_file = self.put("not-dot.md", "hidden file")
        hidden_dir = self.put("hidden-dir/inside.md", "hidden child").parent
        self.put("visible.md", "visible")
        index_directory(self.root, self.db)
        self.assertEqual(status(self.db)["documents"], 3)
        for path in (hidden_file, hidden_dir):
            old = path.stat().st_flags
            os.chflags(path, old | stat.UF_HIDDEN)
            self.addCleanup(os.chflags, path, old)
        result = index_directory(self.root, self.db)
        self.assertEqual(result["removed"], 2)
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(self.hits("hidden"), [])
        self.assertEqual(self.hits("visible"), ["visible.md"])

    def test_portable_scanner_uses_fresh_file_identity(self):
        # Windows DirEntry.stat reports zero st_dev/st_ino, unlike os.stat and
        # os.fstat. Simulate that documented behavior using real local files.
        self.put("notes.md", "hello")
        real_scandir = os.scandir

        class WindowsStyleEntry:
            def __init__(self, entry):
                self.entry = entry
                self.name = entry.name

            def stat(self, **kwargs):
                fields = list(self.entry.stat(**kwargs))
                fields[1:4] = [0, 0, 0]
                return os.stat_result(fields)

            def is_symlink(self):
                return self.entry.is_symlink()

        @contextlib.contextmanager
        def windows_style_scandir(path):
            with real_scandir(path) as entries:
                yield [WindowsStyleEntry(entry) for entry in entries]

        with patch("quietdocindex.index.os.scandir", windows_style_scandir):
            rows = list(_walk_path(self.root.resolve(), Path(), set(), 100, 0))
        self.assertEqual(rows, [("notes.md", "ok", b"hello")])

    def test_portable_scanner_rejects_mismatched_open_file_identity(self):
        source = self.put("notes.md", "hello")
        outside = self.base / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        real_open = os.open

        def replaced_open(path, *args, **kwargs):
            # Simulate a path replacement just as the scanner opens the file.
            return real_open(outside if Path(path) == source.resolve() else path, *args, **kwargs)

        with patch("quietdocindex.index.os.open", replaced_open):
            with self.assertRaisesRegex(IndexErrorInfo, "File changed"):
                list(_walk_path(self.root.resolve(), Path(), set(), 100, 0))

    @unittest.skipUnless(os.name == "posix", "POSIX raw path bytes required")
    def test_non_utf8_filename_is_skipped(self):
        raw = os.fsencode(self.root) + b"/broken-\xff.md"
        try:
            with open(raw, "wb") as stream:
                stream.write(b"secret")
        except OSError as exc:
            if exc.errno != errno.EILSEQ:
                raise
            self.skipTest("Filesystem requires valid Unicode filenames.")
        self.put("valid.md", "hello")
        result = index_directory(self.root, self.db)
        self.assertEqual(result["skipped"], {"invalid_path": 1})
        self.assertEqual(self.hits("hello"), ["valid.md"])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX named pipes required")
    def test_named_pipe_is_never_opened(self):
        os.mkfifo(self.root / "pipe.txt")
        result = index_directory(self.root, self.db)
        self.assertEqual(result["skipped"], {"unsupported": 1})

    def test_database_inside_root_is_excluded_even_with_text_suffix(self):
        self.db = self.root / "index.md"
        self.put("a.txt", "hello")
        self.assertEqual(index_directory(self.root, self.db)["added"], 1)
        self.assertEqual(index_directory(self.root, self.db)["unchanged"], 1)
        self.assertEqual(status(self.db)["documents"], 1)

    def test_database_cannot_be_a_symlink(self):
        outside = self.base / "another.sqlite"
        outside.write_bytes(b"not a database")
        try:
            self.db.symlink_to(outside)
        except (NotImplementedError, OSError):
            self.skipTest("Symlink creation unavailable on this platform.")
        with self.assertRaises(IndexErrorInfo):
            index_directory(self.root, self.db)
        self.assertEqual(outside.read_bytes(), b"not a database")

    def test_non_project_database_is_preserved(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE keep_me (x TEXT)")
            conn.execute("INSERT INTO keep_me VALUES ('hello')")
            conn.commit()
        with self.assertRaises(IndexErrorInfo):
            index_directory(self.root, self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT x FROM keep_me").fetchone()[0], "hello")

    def test_root_binding_and_missing_index(self):
        with self.assertRaises(IndexErrorInfo):
            status(self.db)
        self.assertFalse(self.db.exists())
        index_directory(self.root, self.db)
        other = self.base / "other"
        other.mkdir()
        with self.assertRaises(IndexErrorInfo):
            index_directory(other, self.db)
        self.assertEqual(status(self.db)["root"], str(self.root.resolve()))

    def test_query_is_phrase_not_fts_or_sql_syntax(self):
        self.put("a.md", "alpha")
        self.put("b.md", "beta")
        self.put("c.md", "alpha OR beta")
        self.put("d.md", "a quoted phrase")
        index_directory(self.root, self.db)
        self.assertEqual(self.hits("alpha OR beta"), ["c.md"])
        self.assertEqual(self.hits('"quoted phrase"'), ["d.md"])
        self.assertEqual(self.hits("alpha*"), self.hits("alpha"))
        self.assertEqual(self.hits("x' OR 1=1; DROP TABLE files; --"), [])
        self.assertEqual(self.hits("***"), [])
        self.assertEqual(status(self.db)["documents"], 4)

    def test_stable_tie_order_and_limit(self):
        for name in ["z.md", "b.md", "a.md"]:
            self.put(name, "equal relevance")
        index_directory(self.root, self.db)
        self.assertEqual(self.hits("equal relevance", 2), ["a.md", "b.md"])
        self.assertEqual(self.hits("equal relevance"), ["a.md", "b.md", "z.md"])

    def test_input_limits(self):
        with self.assertRaises(IndexErrorInfo):
            index_directory(self.root, self.db, 0)
        self.assertFalse(self.db.exists())
        index_directory(self.root, self.db)
        for query in (" ", "\0", "a" * 1025):
            with self.assertRaises(IndexErrorInfo):
                search(self.db, query)
        with self.assertRaises(IndexErrorInfo):
            search(self.db, "a", 1001)

    def test_transaction_rolls_back_partial_scan(self):
        self.put("a.md", "old")
        index_directory(self.root, self.db)
        def failing_scan(*_args):
            yield "a.md", "ok", b"new"
            yield "b.md", "ok", b"new"
            raise OSError("simulated failed directory read")
        with patch("quietdocindex.index.scan", failing_scan):
            with self.assertRaises(OSError):
                index_directory(self.root, self.db)
        self.assertEqual(self.hits("old"), ["a.md"])
        self.assertEqual(self.hits("new"), [])
        self.assertEqual(status(self.db)["documents"], 1)

    def test_reset_requires_confirmation_and_does_not_delete_sources(self):
        source = self.put("a.md", "keep this")
        index_directory(self.root, self.db)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(main(["--db", str(self.db), "reset"]), 2)
        self.assertIn("--yes", stderr.getvalue())
        self.assertEqual(status(self.db)["documents"], 1)
        self.assertEqual(reset(self.db), 1)
        self.assertEqual(status(self.db)["documents"], 0)
        self.assertEqual(self.hits("keep"), [])
        self.assertEqual(source.read_text(encoding="utf-8"), "keep this")
        self.assertEqual(index_directory(self.root, self.db)["added"], 1)

    def test_real_cli_subprocess(self):
        self.put("notes.md", "search me")
        cmd = [sys.executable, "-m", "quietdocindex", "--db", str(self.db)]
        for args, expected in [
            (["index", str(self.root)], "added"),
            (["status"], "documents"),
            (["reset", "--yes"], "removed"),
        ]:
            result = subprocess.run(cmd + args, check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(result.stdout)[expected], 1)
        result = subprocess.run(cmd + ["search", "search"], check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout), [])

    @unittest.skipUnless(os.name == "posix", "POSIX file mode required")
    def test_new_local_database_is_private_by_default(self):
        index_directory(self.root, self.db)
        self.assertEqual(self.db.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
