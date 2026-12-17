# 0006. Send Django's reload signals the way stock does

Status: Accepted · 2026-12-13 · [`2f50531`](https://github.com/adamghill/dj-spry/commit/2f50531)

## Context
Reading other dev servers (runserver_plus, Werkzeug, hupper, django-browser-reload, daphne,
livereload) found that dj-spry never sent `autoreload_started` or `file_changed`; it handled
templates with its own SIGUSR1 shortcut. django-browser-reload, template and translation
reloading depend on these signals.

## Decision
- The child sends `autoreload_started` and reports the folders/files receivers registered.
- When one changes, the supervisor passes the path back (as the receiver registered it, not a
  realpath); the child sends `file_changed`. If no receiver handles it, the child asks the
  zygote for a replacement over a request pipe.
- Change classification (`supervisor.plan`): imported modules restart; registered files go to
  the child; other files are ignored while serving.

## Consequences
- Browser reload on template/static edits; `.mo` edits no longer restart.
- A receiver can't veto a restart caused by a Python change (documented).
- `watch_dir` folders outside the project aren't watched (documented).

## Alternatives considered
- Keep the SIGUSR1 template shortcut: removed; it bypassed every other receiver.
- Watch `watch_dir` folders outside the project (e.g. templates in site-packages): deferred;
  library folders change only through installs, which already start a fresh zygote.
