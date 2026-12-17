# 0002. The child runs the project's own runserver; only the server class changes

Status: Accepted · 2026-12-13 · [`2f50531`](https://github.com/adamghill/dj-spry/commit/2f50531)

## Context
Banners, system checks, static serving and other apps' `runserver` overrides (staticfiles,
whitenoise, livereload) all live in the project's `runserver` command. Reimplementing them
would drift from stock.

## Decision
The child runs the project's real `runserver --noreload`. dj-spry only swaps the server class
(`child.inherited_server_cls`) to adopt the inherited socket and drain on SIGTERM.
`sys.argv` is set to look like `manage.py runserver ...` because settings often check it.

## Consequences
- Overrides that keep Django's socketserver work unchanged.
- Django puts `ThreadingMixIn` first in the MRO, so only methods it doesn't define can be
  overridden (an early drain implementation was silently disabled by this).
- Servers that aren't socketservers can't work this way ([0008](0008-refuse-non-socketserver-runservers.md)).
