# 0010. Cache system checks, or run them after serving starts

Status: Rejected · 2026-12-13 (running them after serving, as an opt-in: 2027-01-01)

## Context
System checks cost ~85 ms on the generated project and ~300 ms on a real one, almost all of it
importing the URLconf.

## Decision
- Don't cache check results: their inputs are the Python files whose edit caused the reload.
- Don't run checks after serving starts: stock refuses to serve when they fail. Not as an opt-in
  either: ~15–50 ms isn't worth a flag that serves a project stock wouldn't.

## Consequences
The real reduction came from setting the server up ahead ([0019](0019-warm-server-set-up-ahead.md)). Running the
checks before the save needs partial re-import, which was rejected ([0022](0022-partial-reimport.md)).
