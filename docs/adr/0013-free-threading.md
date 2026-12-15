# 0013. Use free-threaded Python

Status: Rejected (for the zygote) · 2026-12-13

## Context
Asked whether free-threaded builds could speed things up.

## Decision
It doesn't lift the main constraint: `fork()` still copies only the calling thread, so the
zygote stays single-threaded. It could only help inside the child (parallel checks, imports or
background warm-up), at the cost of slower single-threaded code and C extensions that may not
support it yet. Not worth building for now.
