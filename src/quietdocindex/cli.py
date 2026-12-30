"""Argument parsing and deterministic JSON output for QuietDocIndex."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .index import DEFAULT_MAX_BYTES, IndexErrorInfo, index_directory, reset, search, status


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Offline local search for text and Markdown files.")
    cli.add_argument("--version", action="version", version=__version__)
    cli.add_argument("--db", required=True, type=Path, help="explicit path to the SQLite index")
    commands = cli.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="index or update a workspace")
    index.add_argument("root", type=Path, help="directory to scan")
    index.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_BYTES)
    find = commands.add_parser("search", help="search one literal word or phrase")
    find.add_argument("query", help="words or phrase; no FTS query operators")
    find.add_argument("--limit", type=int, default=20)
    commands.add_parser("status", help="show index root and counts")
    clear = commands.add_parser("reset", help="clear indexed content, not source files")
    clear.add_argument("--yes", action="store_true", help="confirm clearing this index")
    return cli


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "index":
            result = index_directory(args.root, args.db, args.max_file_bytes)
        elif args.command == "search":
            result = search(args.db, args.query, args.limit)
        elif args.command == "status":
            result = status(args.db)
        else:
            if not args.yes:
                raise IndexErrorInfo("Reset requires --yes. Source documents are never deleted.")
            result = {"removed": reset(args.db)}
    except (IndexErrorInfo, OSError, sqlite3.Error, UnicodeError) as exc:
        print(f"quietdoc: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0
