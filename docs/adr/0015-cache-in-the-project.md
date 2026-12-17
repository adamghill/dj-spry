# 0015. Keep the cache in the project's `.dj_spry_cache/`

Status: Accepted · 2026-12-13 · [`3ebf27f`](https://github.com/adamghill/dj-spry/commit/3ebf27f)

## Context
The cache (preload lists, URL memo, migrations hash) lived in `~/.cache/dj-spry/` keyed by
project path: it outlived moved/deleted projects and was lost on every container restart.

## Decision
- `.dj_spry_cache/` in the project, one set of files per interpreter, like `.pytest_cache`.
- A `.gitignore` (`*`) and `CACHEDIR.TAG` are written before anything else.
- Fall back to `~/.cache/dj-spry/` when the project isn't writable.
- The watcher ignores the cache and state dirs.

## Consequences
The new tests found a receiver watching the whole project (`watch_dir(BASE_DIR, "**/*.json")`)
turning cache writes into a restart loop; the ignore fixes it.
