# 0008. Refuse runservers that aren't socketservers (daphne, channels)

Status: Accepted · 2026-12-13

## Context
Tested in the example project: staticfiles, `whitenoise.runserver_nostatic` and
django-livereload-server work with `dev`. daphne (and channels 4, which uses it) replaces the
server with one that takes `application=..., endpoints=...`; the child crashed with a
`TypeError` and the zygote answered 503 forever.

## Decision
`child.unsupported` detects a server that isn't a socketserver. The child exits with
`state.EXIT_UNSUPPORTED`; the zygote and supervisor pass it on and stop with
"use `manage.py runserver` with this project".

## Alternatives considered
- Real daphne support: deferred. daphne can serve on an inherited socket (`fd:fileno=N`
  endpoint), but would need its own drain logic ([0004](0004-supervisor-owns-the-socket-servers-drain.md)).
- Also deferred, from the same survey of other dev servers:
  - runserver_plus (Werkzeug) could adopt the socket through `WERKZEUG_SERVER_FD` with
    `WERKZEUG_RUN_MAIN=true`, via a `--command` option.
  - Reload on SIGHUP (from hupper), for editor and script integration: a few lines.
