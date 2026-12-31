# Changelog

## Unreleased

- Add support for Python 3.15.
- Fix Ctrl+C sometimes printing a `KeyboardInterrupt` traceback and leaving a temporary directory behind, mostly when the signal arrives twice (as it can under `uv run` or `just`).

## 0.1.0

- First release.
