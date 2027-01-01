# Changelog

## Unreleased

## 0.2.0

- Add `--cert-file` and `--key-file` to serve HTTPS.
- Add support for Python 3.15.
- Fix Ctrl+C sometimes printing a `KeyboardInterrupt` traceback and leaving a temporary directory behind, mostly when the signal arrives twice (as it can under `uv run` or `just`).
- Reload faster in projects with many libraries: files outside the project are no longer checked between a save and its reload.
- Reload faster when there are unapplied migrations: the check is skipped if nothing changed, and its warning is shown again.
- Keep what earlier runs learned about which modules to preload after a Docker image or virtual environment is rebuilt with the same packages.
- Fix an edit being ignored if it came right after a reload and kept the file's old modification time.
- Print the "serving" line to stderr, like the other messages from `dj-spry`.

## 0.1.0

- First release.
