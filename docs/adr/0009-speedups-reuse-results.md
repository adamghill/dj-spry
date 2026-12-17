# 0009. Speedups reuse results, never change them

Status: Accepted · 2026-12-13/14 · [`3ea8804`](https://github.com/adamghill/dj-spry/commit/3ea8804), [`308cb3d`](https://github.com/adamghill/dj-spry/commit/308cb3d), [`728b5c3`](https://github.com/adamghill/dj-spry/commit/728b5c3)

## Context
Profiling a generated project (25 apps, 300 models with admin, 525 migrations) and a real one
showed per-reload work whose result rarely changes:
- the first page that reverses a URL spent ~130 ms in `regex_helper.normalize()` over ~15,000
  patterns, mostly repeated per ModelAdmin;
- the migrations check imported every migration file (65–100 ms);
- the migrations check's first database connect in a new process (~55 ms to local Postgres).

## Decision
Skip or move such work only where the result is provably the same as stock's (`speedups.py`):
- **URL memo:** memoize `normalize()` by pattern text, saved to the project cache keyed by Django
  version. Callers get fresh copies, so nothing can mutate stored results.
- **Migrations check:** hash its inputs (migration file names/sizes/mtimes, `django_migrations`
  rows, default database, `INSTALLED_APPS`, `AUTH_USER_MODEL`, `MIGRATION_MODULES`; ~2 ms).
  Skip only when the hash matches one saved after a check that printed nothing. *Amended by
  [0025](0025-replay-the-migrations-warning.md): skip whenever the hash matches, and print again what that check printed.*
- **Database connection:** the warm server ([0019](0019-warm-server-set-up-ahead.md)) opens it ahead; serving starts by closing
  connections that died (`is_usable`, 0.2 ms). The query still runs at reload time.

## Consequences
- First admin page after a reload 145 → 70 ms; edit → served 335 → 273 ms (generated project).
- Migrations check 56–71 → 6–8 ms on a real project.
- The migrations warning appears exactly when stock shows it, including after
  `migrate app zero` in another terminal.

## Alternatives considered
- Cache or defer system checks: [0010](0010-system-checks-not-cached-or-deferred.md).
- Propose the in-process URL memo to Django (alone it took the first admin page 131 → 74 ms):
  deferred, not started.
- Warm the first request (URL tables, templates, DB) or replay the last GET: deferred;
  replaying GETs with side effects is risky. The memo and the connection cover part of it.
