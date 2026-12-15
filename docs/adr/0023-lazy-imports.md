# 0023. Python 3.15 lazy imports (PEP 810)

Status: Rejected · 2026-12-14

## Context
Python 3.15 has a global switch, `PYTHON_LAZY_IMPORTS=all` / `-X lazy_imports=all`, that makes
every top-level import lazy without Django's cooperation. Benchmarked on the example project with
3.15 in a scratch venv:

| | normal | lazy all |
|---|---|---|
| dj-spry, view edit | 56 ms | 52 ms |
| dj-spry, settings edit | 324 ms | 287 ms |
| stock, view edit | 1194 ms | 1148 ms |

## Decision
Don't build anything for it. Gain is small because dj-spry already removes library import cost.
Risk: imports done only for side effects (`import myapp.signals`) never run, and receivers go
silently missing. At most a README note that users can combine it with `dev` at their own risk.
