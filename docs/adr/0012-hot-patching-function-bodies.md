# 0012. Patch function bodies in place

Status: Deferred · 2026-12-13

## Context
When an edit only changes a function body, swap the new code into the running server
(jurigged, IPython autoreload) instead of forking: ~5 ms reloads, and in-memory state and an
attached debugger survive.

## Decision
Not pursued. It's the one idea that's genuinely not stock-like. Partial re-import went
after the same cost with a fresh process each time, and was rejected for serving stale state
([0022](0022-partial-reimport.md)).
