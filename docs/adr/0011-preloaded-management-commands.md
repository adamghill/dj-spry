# 0011. Run other `manage.py` commands from the preloader (`dj test`)

Status: Rejected · 2027-01-01 (deferred 2026-12-13)

## Context
Spring-for-Rails idea. On the generated project, stock: `check` 380 ms, `shell -c pass` 270 ms,
`test` with no tests 430 ms; forking would save about half. Bigger: one DB test took 22 s
because building the test DB ran 525 migrations.

So there are two ideas: fork test runs from the preloader, and reuse the migrated test DB,
rebuilding it when what built it changes.

## What we measured
A throwaway prototype on another generated project (511 migrations). It copied the migrated DB
and found the copy by a hash of the migrations, the project files they import or read, the
settings and the installed packages. A whole pytest run with one DB test (first builds timed
once, the rest medians of 3):

| | SQLite | Postgres |
|---|---|---|
| stock | 3.4 s | 3.9 s |
| pytest-django `--no-migrations` (data migrations don't run) | 0.44 s | 0.87 s |
| pytest-django `--reuse-db` | 0.47 s | 0.63 s |
| prototype | 0.48 s | 0.72 s |

- The prototype was right where `--reuse-db` kept old data: after editing a migration, or a module
  or data file it uses, and after switching to a branch without one of the migrations.
  `--create-db` fixes those too, when you remember it.
- Forking a run with no DB from a process with the libraries loaded: 389 → 114 ms.

Not tried: parallel runs, several databases, a real project.

## Decision
Neither belongs in dj-spry.
- Reusing the DB is no faster than pytest-django. Knowing when to rebuild is the only gain, and it
  needs nothing from the preloader: it would be a small pytest plugin of its own.
- About 0.3 s per test run doesn't justify running other commands from the preloader.

## Consequences
For fast test runs: `--reuse-db`, plus `--create-db` after editing a migration or switching
branches.
