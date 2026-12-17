# 0025. Replay the unapplied-migrations warning while its inputs are unchanged

Status: Accepted · 2026-12-15 · amends [0009](0009-speedups-reuse-results.md)

## Context
[0009](0009-speedups-reuse-results.md) skips runserver's unapplied-migrations check "only when the hash matches one saved after a
check that printed nothing". A project with unapplied migrations never gets that skip, so every
reload runs the full check: import every migration file and build the graph.

Field test on a large Docker-based project (DRF throughout) with
migrations it hadn't applied: the check cost ~225 ms of an ~800 ms reload, more than the URLconf
(~180 ms) and the other system checks (~70 ms) together. Feature branches often have
unapplied migrations, and some teams leave a local database behind on purpose.

The warning is a function of the same inputs [0009](0009-speedups-reuse-results.md) already hashes. Stock's `check_migrations`
reads the default database's `django_migrations` table and the migration graph. The graph is
built from the migration files and `INSTALLED_APPS`/`MIGRATION_MODULES`. It prints the count of
unapplied migrations and the sorted app labels. Nothing else goes into the text.

## Decision
Keep [0009](0009-speedups-reuse-results.md)'s key. Save what the check wrote along with it, not only whether it wrote nothing:

- Run stock's check as now, recording each `stdout.write(...)` call's arguments, already
  styled. Save `{"key": ..., "writes": [...]}`. An empty list is today's `"clean"`.
- When the key matches, replay the recorded writes through `cmd.stdout.write` in order and
  return. Output is byte-for-byte what stock printed for the same inputs.
- Add to the key whether the command's style colors output (`cmd.style.NOTICE("x") != "x"`), so
  `--no-color`, `DJANGO_COLORS=nocolor` or a non-tty never replays escape codes.
- Save only when stock's check returned normally. If it raises (the database is down mid-check,
  a broken migration file), nothing is saved and the error surfaces as in stock.
- Skip and replay only when `type(cmd).check_migrations` is Django's own
  `BaseCommand.check_migrations`. A project's override may print things that depend on other
  inputs, so it always runs. (This tightens the clean skip too: it makes the same assumption today.)

The invariant changes from "skipped only while its inputs are unchanged" to "skipped or replayed
only while its inputs are unchanged, and only for Django's own check". Guard: a test that applies
one of two migrations in another process (`migrate app 0001`) between reloads. The warning must
change from 2 to 1 unapplied, then disappear after `migrate`. It must reappear after
`migrate app zero`.

## Consequences
- Reloads with unapplied migrations: ~225 → ~5–8 ms for the check on the field project (the
  hash cost measured in [0009](0009-speedups-reuse-results.md)).
- The warning still appears on every reload, as stock shows it, with the same count and apps.
- Migration file contents count through mtime and size, as in [0009](0009-speedups-reuse-results.md). A same-size edit with the
  mtime set back would replay a stale count. The skip already accepts this, and it is rarer than
  the same-second bytecode edge `drop_bytecode` covers.

## Alternatives considered
- Leave it ([0009](0009-speedups-reuse-results.md) as is): the common feature-branch case pays the full check on every reload.
- Cache the migration plan rather than the output: more state to keep correct, and nothing
  else uses the plan.
- Run the check after serving starts: that is [0010](0010-system-checks-not-cached-or-deferred.md)'s deferred option. It changes when the warning
  prints, which [0009](0009-speedups-reuse-results.md) rules out for speedups.
