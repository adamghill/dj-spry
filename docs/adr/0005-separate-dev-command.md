# 0005. A separate `dev` command; don't override `runserver`

Status: Accepted · 2026-12-13

## Context
"Drop-in" could mean replacing `runserver` itself. The command was first called `devserver`,
then renamed `dev`.

## Decision
Ship `manage.py dev`, which takes `runserver`'s arguments and dj-spry's own options
(`dev.split_args`). Leave `runserver` alone.

## Consequences
- `runserver` stays the fallback when dj-spry misbehaves, and for IDE debugging (IDE debuggers
  start threads in every process, the zygote included).
- No ordering fights with staticfiles/daphne/channels/django-extensions over who owns
  `runserver`, and the child can find the real `runserver` without a "next one" lookup.
- Tools that launch `runserver` (PyCharm configs, compose files) keep working unchanged.

## Alternatives considered
- Override `runserver`: rejected for the reasons above. An opt-in setting or a two-line
  user-side override is possible if someone asks.
- Make `dev --noreload` run plain `runserver --noreload` (today it still reloads): rejected;
  use `runserver --noreload`.
