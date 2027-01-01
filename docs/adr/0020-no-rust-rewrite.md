# 0020. Rewrite in Rust; vendor or rewrite watchfiles

Status: Rejected · 2026-12-14

## Context
Measured breakdown of a view-edit reload: example project 60 ms (28 ms noticing, 5 setup,
19 checks, 4 migrations, 4 serving); real project ~400 ms, mostly importing the URLconf
(django-ninja/pydantic model building).

## Decision
Neither.
- The time is the project's own Python being re-run; Rust can't speed that up. Re-running less
  of it can, but not safely ([0022](0022-partial-reimport.md)).
- The supervisor and zygote are a few ms of Python per reload.
- watchfiles is already Rust; its ~15 ms floor on macOS is FSEvents' delivery latency. kqueue
  ([0017](0017-kqueue-per-file-watching.md)) avoids it; on Linux inotify is already near-instant.
