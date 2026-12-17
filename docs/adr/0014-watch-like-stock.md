# 0014. Reload on everything stock would reload on

Status: Accepted · 2026-12-13/14 · [`5c1598d`](https://github.com/adamghill/dj-spry/commit/5c1598d), [`78a8b85`](https://github.com/adamghill/dj-spry/commit/78a8b85), [`b9784e8`](https://github.com/adamghill/dj-spry/commit/b9784e8), [`880b29a`](https://github.com/adamghill/dj-spry/commit/880b29a), [`106527d`](https://github.com/adamghill/dj-spry/commit/106527d)

## Context
Stock restarts a fresh interpreter, which re-reads everything. A forked server inherits what the
zygote held, and the supervisor only knows the files it was told about. Each case below was
found serving old code where stock didn't.

## Decision
The supervisor's job is to see every change stock would act on, and nothing it wouldn't:
- **Installed packages** (`Supervisor.check_packages`): a change to site-packages starts a fresh
  zygote once its mtime is stable for 1 s, so never mid-install. Found: `.pth` files (editable
  installs) and optional deps probed at import (DRF's `markdown`) were otherwise missed.
- **`.env`, `.env.*` and `--watch PATH`** restart the zygote: a preloaded library may have
  loaded settings that read them. Missing `--watch` paths are polled.
- **Modules imported later:** the child reports modules again after any request that grew
  `sys.modules` (an `import` inside a view). Stock rescans `sys.modules` every second.
- **Code outside the project:** editable installs' source folders from PEP 610
  `direct_url.json` get OS events (`supervisor.editable_roots`); other loaded files outside the
  project and stdlib (`PYTHONPATH`, `.pth`) are stat-polled once a second.
- **Stale bytecode:** a changed `.py` file's `.pyc` is deleted before acting (`drop_bytecode`).
  Two same-size edits within a second could otherwise run old code; stock has the same bug.

## Consequences
Documented limitations instead of fixes: Docker bind mounts without events
(`WATCHFILES_FORCE_POLLING=1`), a possible Linux inotify limit (`node_modules` already
ignored), `watch_dir` outside the project ([0006](0006-follow-stocks-reload-signals.md)).

## Alternatives considered
- Restart on any file the zygote opened while preloading: more general; dotenv + `--watch`
  covered the real cases.
- Mark `PYTHONPATH`/`.pth` unsupported: the poll was a couple of lines on top of the existing one.
- A `--poll` option: watchfiles' own `WATCHFILES_FORCE_POLLING` already does it.
- Compile changed files in the supervisor instead of deleting bytecode: deleting is simpler.
- `.gitignore`/`.dockerignore` as an ignore list: rejected; `.gitignore` usually lists `.env`
  (and `local_settings.py`, `.mo`), which must be watched. Hashing big files was fixed by
  hashing only files that could reload something ([0016](0016-skip-saves-that-change-nothing.md)).
