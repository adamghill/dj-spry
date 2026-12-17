# 0016. Skip saves that change nothing (content hashes)

Status: Accepted · 2026-12-13/14 · [`0ef4deb`](https://github.com/adamghill/dj-spry/commit/0ef4deb), [`6c09214`](https://github.com/adamghill/dj-spry/commit/6c09214), [`ab9da19`](https://github.com/adamghill/dj-spry/commit/ab9da19), [`673be9d`](https://github.com/adamghill/dj-spry/commit/673be9d)

## Context
Stock reloads on any mtime change, so saving an unchanged file restarts the server.

## Decision
- The supervisor keeps a 16-byte hash per file, in memory only (`ContentHashes`, ~250 B/file).
- Project files the server imported and files the zygote holds are hashed when the server
  reports, and only if not modified after its fork (it may hold older content).
- `.env` and `--watch` files are hashed when the zygote starts (a no-op save of one would
  otherwise cost a ~1 s preloader restart). Templates/static are hashed on first change.
- While the server is down, any save retries, as stock.
- Each hash keeps the file's ctime: an event for a file whose ctime hasn't moved is dropped
  silently (macOS FSEvents reported files untouched for hours).
- `plan` decides first; only files that could reload something are hashed.

## Consequences
A 300 MB SQLite DB written every request cost 2.53 s CPU per 20 writes before the last rule,
0.13 s after.

## Alternatives considered
- Hash every file up front: reads whole static folders for nothing.
- Persist hashes to disk: no need; they rebuild as servers report.
