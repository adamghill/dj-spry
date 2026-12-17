# 0004. The supervisor owns the socket; replaced servers drain

Status: Accepted · 2026-12-13 · [`2f50531`](https://github.com/adamghill/dj-spry/commit/2f50531)

## Context
Originally the zygote bound the socket and the old child was killed on reload. A zygote restart
closed the socket (connection refused), and in-flight requests were cut off.

## Decision
- The supervisor binds the listening socket once; zygotes and children inherit it. Nothing
  else may close it, so connections during a reload wait in the backlog.
- On reload the zygote SIGTERMs the old child and forks the next at once. The old child stops
  accepting, finishes requests in progress (up to 2 s) and exits.
- A connection counts as busy from accept. Streaming non-file responses (browser-reload's
  event stream) don't count, or every reload would wait the full 2 s.
- The child exits when its zygote dies, so no orphan serves old code.
- Idle pending connections are closed at fork so they don't get a 503 meant for requests.

## Consequences
No refused or dropped requests during reloads. Old and new servers overlap briefly, which
matters for ports bound in `ready()` (debugpy: retry `listen()`).

## Alternatives considered
- Honor a custom runserver's `default_port`/`default_addr`: the supervisor binds before Django
  loads, so `dev` with no address uses 8000. Loading the project's command in a subprocess
  (~0.3 s) wasn't worth it without a project that needs it; documented: pass the address.
