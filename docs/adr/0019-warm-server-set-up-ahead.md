# 0019. Set the next server up ahead (warm server)

Status: Accepted · 2026-12-14 · [`d04f08f`](https://github.com/adamghill/dj-spry/commit/d04f08f), [`e36cae2`](https://github.com/adamghill/dj-spry/commit/e36cae2), [`dba842c`](https://github.com/adamghill/dj-spry/commit/dba842c), [`41da99b`](https://github.com/adamghill/dj-spry/commit/41da99b), [`80ed57b`](https://github.com/adamghill/dj-spry/commit/80ed57b), [`dc8a953`](https://github.com/adamghill/dj-spry/commit/dc8a953)

## Context
On a real project, `django.setup()` (settings, apps, models, every `ready()` including Sentry and
Logfire) cost ~326 ms per reload.

## Decision
- Once the current server reports, the zygote forks a warm server that runs `django.setup()`
  and waits, output held back. On a reload it becomes the server. It is never forked from, so
  threads its `ready()` starts are fine.
- It's used only if no project file it read (modules, and any file opened: audit hook) changed:
  - the supervisor sends `touched` paths before forking (primary); >500 files rules it out;
  - ctime after its fork (second guard);
  - files it looked for and didn't find count only if they appear;
  - library files are ignored, even in a `.venv` inside the project.
- Each cold fallback logs why (not on the first start).
- Threads its `ready()` starts are logged once with package names (`tell_warm_threads`).
- Two identical setup failures in a row turn it off for that zygote, said once.
- `DJ_SPRY_WARM=0` turns it off.

## Later fixes that shaped this
- On a real project every reload went cold: package metadata probes `entry_points.txt` files that
  don't exist, and "missing" read as "deleted". → missing files count only if they appear;
  library files ignored.
- ctime alone served stale code on 1-second timestamps (1 of 8 edits on HFS+). → `touched`.
- A scheduler started in `ready()` ran twice (12 jobs in 3 s instead of 6); dj-spry can't tell it
  from a harmless sender thread. → the one-time log line and a README section.
- `ready()` binding a fixed port failed every warm setup, logging each reload. → give up after two.

## Consequences
View edits: real project 707 → 461 ms (setup 326 → 7 ms); generated 242 → 128 ms; example
~65 → ~50 ms. Costs: one idle process, wasted setup after model/admin edits, `ready()` work
running twice for a while, and debugpy attach needs `DJ_SPRY_WARM=0`.

## Alternatives considered
- Fork from a second tier after setup: [0018](0018-second-zygote-after-setup.md).
