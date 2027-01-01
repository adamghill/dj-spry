# 0022. Partial re-import of changed modules

Status: Rejected · 2027-01-01 (prototyped 2026-12-14) · [`f59708e`](https://github.com/adamghill/dj-spry/commit/f59708e) ([#8](https://github.com/adamghill/dj-spry/pull/8), closed)

## Context
After the warm server, what's left on a real project is system checks importing the URLconf
(~265 ms, pydantic/ninja model building). It's project code, so it can't be preloaded, but most
of it didn't change.

The prototype (`DJ_SPRY_PARTIAL=1`, `partial.py`) had the warm server import the URLconf and run
the checks ahead. When only modules first imported after `django.setup()` changed (views, APIs,
forms), it dropped them, their project importers (from AST import statements) and every urlconf,
then imported them again. Anything imported during setup, or a re-import that raised, reloaded
in full.

## Decision
Not merged, not even as an opt-in: it can serve wrong results with no error, and the rule is to
behave like stock runserver. Each of these was right with the flag off and wrong with it on:

| pattern | flag off | flag on |
|---|---|---|
| a `@receiver` in `views.py`, after an edit to that file | runs once | runs twice, old code and new |
| a view registers a handler in a dict in `models.py`, and its name is edited | new name | old and new names |
| a view loads a module with `import_string`, and that module is edited | new value | old value |

- Falling back to a full reload only helps when the re-import raises. None of these do.
- Signals and dynamic imports could be special-cased. Registries in general can't: what the old
  module changed in other modules stays.
- A flag leaves the user to work out whether their project is safe, and the failure looks like a
  bug in their own code.

## Consequences
- View edits keep the cost of importing the URLconf. What the prototype saved:
  - Example project: 52 → 42 ms (median of 8 edits).
  - Example project plus 40 generated ninja modules (200 endpoints): 157 → 46 ms.
  - Copy of a real project: 240 → 99 ms.
- Any new attempt has to get the three patterns above right first.

## Alternatives considered
- Patch function bodies in place: [0012](0012-hot-patching-function-bodies.md).
