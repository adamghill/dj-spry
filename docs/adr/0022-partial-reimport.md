# 0022. Partial re-import of changed modules

Status: Experimental, opt-in, being tested · 2026-12-14 · [`1ed67bd`](https://github.com/adamghill/dj-spry/commit/1ed67bd), branch [`partial-reimport`](https://github.com/adamghill/dj-spry/tree/partial-reimport)

## Context
After the warm server, what's left on a real project is system checks importing the URLconf
(~265 ms, pydantic/ninja model building). It's project code, so it can't be preloaded, but most
of it didn't change. A scratch experiment: `www/views.py` edit 418 + 26 ms → 8 + 14 ms.

## Decision
With `DJ_SPRY_PARTIAL=1` (`partial.py`):
- The warm server also imports the URLconf and runs the checks ahead.
- When only modules first imported after `django.setup()` changed (views, APIs, forms), it
  drops them, their project importers (from AST import statements) and every urlconf, imports
  them again, and serves.
- Package attributes pointing at dropped modules are removed (`from shop import views` returned
  the old module: silently stale; found and fixed).
- Models, `admin.py`, `apps.py`, settings, anything imported during setup: full reload.
- A re-import that raises exits with `state.EXIT_PARTIAL_FAILED`; the zygote forks cold.

## Consequences
- Real project copy: view edit 240 → 99 ms (checks 169 → 15 ms); a schema edit re-importing 20
  modules 146 ms, and the field shows in ninja's schema. Example project 60 → 53 ms.
- All 110 tests pass with it on and off.
- Not handled: libraries that cache project classes (DRF settings' imported classes, routers
  attached to old objects, receivers connected twice). That's why it's opt-in.
- The warm server is used once and thrown away, so re-imports never pile up.

## Alternatives considered
- Patch function bodies in place: [0012](0012-hot-patching-function-bodies.md).
