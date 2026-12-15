# 0007. watchfiles is a required dependency

Status: Accepted · 2026-12-13

## Context
Without watchfiles, dj-spry stat-polls the tree every 0.5 s, which gives back much of the speed.

## Decision
`watchfiles` moves from an optional extra to `dependencies`. The polling fallback stays in the
code for platforms without a wheel.

## Consequences
Simpler install (`pip install dj-spry`). In the umbrella package, dj-spry itself stays
behind a `[dev]` extra so it never ships to production.
