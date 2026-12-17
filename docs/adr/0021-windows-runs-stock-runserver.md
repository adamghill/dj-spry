# 0021. Windows: `manage.py dev` runs the stock runserver in-process

Status: Accepted · 2026-12-14 · [`f92e7c2`](https://github.com/adamghill/dj-spry/commit/f92e7c2)

## Context
No `os.fork` on Windows. `python -m dj_spry` already fell back to stock runserver, but
`manage.py dev` first re-launched itself with `os.execv`, which on Windows starts a new process
and ends the old one: the server detaches from the terminal.

## Decision
Without `os.fork`, `dev` runs the stock `runserver` in the same process (dj-spry's own options
ignored, with a message) and sets `sys.argv` so Django's reloader re-runs `runserver`.

## Consequences
No speedup on Windows. WSL is Linux: works, best with the project in the Linux filesystem
(under `/mnt/c` watchfiles polls). Untested on Windows itself; the test removes `os.fork` on macOS.
