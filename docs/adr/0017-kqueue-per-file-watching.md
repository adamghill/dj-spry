# 0017. Per-file kqueue events on macOS

Status: Prototype, not merged · 2026-12-13 · [`4a2adf7`](https://github.com/adamghill/dj-spry/commit/4a2adf7), branch [`kqueue-watch`](https://github.com/adamghill/dj-spry/tree/kqueue-watch), draft [PR #1](https://github.com/adamghill/dj-spry/pull/1)

## Context
watchfiles yields a batch once `step` ms pass with no new event. dj-spry lowered `step` from 50
to 5 ms (`2626d39`), bringing write → batch to ~21 ms on macOS; the floor (~14 ms) is FSEvents'
directory-level delivery. kqueue reports a write to an open file in ~0.2 ms.

## Decision (prototype)
- `kq.FileWatcher` watches the files that matter most (imported project modules, zygote's
  project files, dotenv and `--watch`) in a thread; watchfiles covers everything else; both
  feed one queue.
- 3 ms settle after the last event; atomic saves re-open the path (5 ms polling); a save seen by
  both watchers passes once (by ctime); raises the soft fd limit, at most 4096 files.
- `DJ_SPRY_KQUEUE=0` turns it off.

## Consequences
44–48 ms vs 56–59 ms median on the example project (~11 ms, less than the 20 ms gap). Open
question: is ~200 lines and a second watcher thread worth it. Not tried on a real project.

## Alternatives considered
- Vendor or rewrite watchfiles: rejected ([0020](0020-no-rust-rewrite.md)).
- Linux: inotify via watchfiles is already near-instant; nothing to do.
