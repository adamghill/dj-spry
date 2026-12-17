# 0001. Fork each server from a preloaded zygote

Status: Accepted · 2026-12-13 · [`2f50531`](https://github.com/adamghill/dj-spry/commit/2f50531)

## Context
Stock `runserver` starts a new interpreter on every change: it re-imports Django and every
library, then runs setup and checks. On the example project that is ~1.2 s per reload (~0.5 s
with django-watchfiles). Most of it is importing code that never changes between saves.

## Decision
Three processes:
- **Supervisor:** watches files, binds the socket, decides what a change means.
- **Zygote** ("preloader" in logs): single-threaded, holds Django and library imports, never
  calls `django.setup()`.
- **Server child:** forked from the zygote per reload; imports project code and serves.

The rule for everything after: behave like stock runserver, only faster. Anything not
provably safe to preload stays out of the zygote.

## Consequences
- Unix only (`os.fork`); see [0021](0021-windows-runs-stock-runserver.md) for Windows.
- The zygote must never have a live thread when it forks (`fork()` copies only the calling
  thread). Much of what follows exists to protect this ([0003](0003-preload-only-what-is-provably-safe.md)).
- Edits to files the zygote holds (e.g. `settings.py`) cost a full restart, about stock speed.

## Alternatives considered
- Keep stock's reloader and just watch faster (django-watchfiles): still pays every import.
- Reload modules in place: not stock-like; revisited much later as opt-in ([0022](0022-partial-reimport.md)).
- Start the new zygote while the old one exits (~20 ms on settings edits): rejected; the old
  zygote could write state files after the supervisor cleared them for the new one.
