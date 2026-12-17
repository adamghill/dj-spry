# 0003. Preload only library modules that are provably safe to fork

Status: Accepted · 2026-12-13 · [`2f50531`](https://github.com/adamghill/dj-spry/commit/2f50531), [`a10509d`](https://github.com/adamghill/dj-spry/commit/a10509d), [`12f5d3f`](https://github.com/adamghill/dj-spry/commit/12f5d3f), [`6a484ae`](https://github.com/adamghill/dj-spry/commit/6a484ae), [`dcaa88e`](https://github.com/adamghill/dj-spry/commit/dcaa88e), [`28ba754`](https://github.com/adamghill/dj-spry/commit/28ba754)

## Context
The zygote must stay single-threaded, must never run an import that fails, and must not hold
state that every forked server would wrongly share.

## Decision
- **Candidates:** only modules under stdlib/site-packages. Project code is what changes.
- **Learning:** each server reports the library modules it imported; the zygote preloads them
  for next time, after the server is already serving, and yields to a waiting reload.
- **Probing:** new candidates are imported in a throwaway fork first (`preload.probe`); only
  clean ones are imported in the zygote. All candidates settle in one round (`probe_all`).
- **Threads:** a module whose import leaves a thread alive, counted from the OS
  (`preload.os_thread_count`, native threads included), is excluded.
- **Blame:** a failure caused by a project file (`preload.blame`, `settings_blame`) lasts until
  that file changes; only a library's own failures are cached as bad.
- **Settings that start threads:** once seen, later probes make settings access raise
  (`settings_guard`); readers go to `needs_settings`, blamed on the settings file. The log names
  the settings lines and libraries and points to `AppConfig.ready()`.
- **Never preloaded** (`NEVER_PRELOAD`): libraries whose import-time state must be per-process
  (django-browser-reload's `version_id`) or that break when forked (debugpy).
- **Pinned:** every file the zygote has loaded restarts it when changed.
- Escape hatches: `--exclude MODULE`, `--no-preload`.

## Later fixes that shaped this
- A settings typo made ninja's modules "bad" for good; pydantic hid the cause. → blame rules,
  plus `sys.modules` rollback after a failed probe.
- logfire/OpenTelemetry ran a short thread pool at import; macOS then aborted every forked child
  touching Objective-C (`getproxies()`). → the zygote runs with
  `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES` (removed again in each child). **This is only sound
  because of the OS thread count:** a finished thread holds no locks, a live one keeps the module
  out. A thread just joined may linger in the OS count, so an excess gets 100 ms to clear.
- A project whose settings start Sentry/Logfire found one bad module per save, then took 46 s
  (~100 probe rounds) to learn, blocking a reload for 38 s. → one-round probing, the settings
  guard, `_Reimports` (rolled-back modules keep side effects, e.g. ninja's URL converter).

## Consequences
- Import-time state of preloaded libraries is shared by every server; receivers and checks from
  them register before the project's.
- `RUN_MAIN`-guarded code in `settings.py` runs only in the first server, because a preloaded
  library loads settings in the zygote. Per-server code belongs in `ready()`.
