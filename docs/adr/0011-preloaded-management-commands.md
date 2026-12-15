# 0011. Run other `manage.py` commands from the preloader (`dj test`)

Status: Deferred · 2026-12-13

## Context
Spring-for-Rails idea. On the generated project, stock: `check` 380 ms, `shell -c pass` 270 ms,
`test` with no tests 430 ms; forking would save about half. Bigger: one DB test took 22 s
because building the test DB ran 525 migrations; `--keepdb` brings it to 0.8–1 s but needs a
file-based SQLite test DB and doesn't notice migration edits.

## Decision
Not now. It's a separate feature, best led by automatic test-DB reuse that rebuilds when
migrations change. Possibly the biggest day-to-day DX win measured.
