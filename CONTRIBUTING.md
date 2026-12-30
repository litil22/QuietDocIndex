# Contributing

Useful contributions include reproducible bug reports, correctness fixes,
performance measurements, portable filesystem behavior and small improvements
to the CLI. Open an issue before a significant feature or architecture change.
Check existing issues and open pull requests before working on a reported bug.

## Local checks

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python -m pip wheel --no-deps --wheel-dir dist .
```

Add a regression test for every behavior change. Use synthetic test data;
never commit personal documents, SQLite indexes, logs containing full document
content, or secrets. Keep dependencies minimal and document any new ones.

AI-assisted contributions are welcome if disclosed and verified. State the
actual tests run and any unverified limitations. Do not misrepresent authorship,
personal testing, or review. Keep pull requests scoped and concise.

Contributions are licensed under the repository's MIT license.
