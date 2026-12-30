# AGENTS.md

dj-spry is a Django dev server: a supervisor watches files, a single-threaded *zygote* holds
framework/library imports and the listening socket, and each reload forks a *server child* that
runs the project's real `runserver --noreload`. **The rule: behave like stock runserver**, only
faster. Anything we can't prove safe to preload stays out of the zygote.

Before proposing a new approach, check `docs/adr/` for rejected and deferred ideas: a Rust
rewrite, lazy imports and overriding `runserver` have already been measured and turned down.

Conventions: `../django-lib-conventions/docs/conventions.md`, plus dj-bebop's layer (`../dj-bebop/docs/conventions.md`), which is stricter.

## Commands

```bash
just sync      # .venv with the dev group (latest Django)
just test      # ~90s, starts real servers; bytecode on (env -u PYTHONDONTWRITEBYTECODE)
just matrix    # the CI matrix (python x django) via nox + uv
just bench     # reload latency vs stock
just lint      # ruff check + format --check; `just fmt` fixes
just type      # ty on src/ (tests are left out)
just check     # lint + type + test: run before you commit
cd example && ../.venv/bin/python manage.py dev            # try it by hand
```

Release: bump `version` in `pyproject.toml` (the only place it lives), then push a `X.Y.Z` tag;
`.github/workflows/release.yml` publishes to PyPI with trusted publishing.

Tests copy `example/` to a temp dir and edit files there; never edit `example/` from a test.
The cache goes in the copy's `.dj_spry_cache/`; they also set `XDG_CACHE_HOME` so the fallback
never touches `~/.cache`.

## Invariants

One line per rule: the rule, why, and what guards it. Guards are tests that fail when the
rule's code is removed (mutation-checked), unless marked *(unchecked)*. How each mechanism
works is in `docs/adr/` and the docstrings.

**Zygote**
- **Never calls `django.setup()`**: project models only import after setup, and project code is
  what changes. Guard: `test_the_zygote_never_sets_django_up`.
- **No live thread at fork**, counted from the OS (`preload.os_thread_count`, native too):
  `fork()` copies one thread. A cached module that starts one restarts the zygote (exit 3).
  Guard: `test_thread_counting_sees_threads_python_does_not_track`,
  `test_a_fork_has_one_os_thread` (the OS count must be live in a fork, not the parent's).
- **macOS: `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES` in the zygote, removed in the child**: macOS
  aborts on "ever had a thread"; safe only because of the OS thread count above.
  Guard: `test_a_library_that_ran_a_thread_at_import_can_be_preloaded` (macOS).
- **Never runs an import that fails**: candidates are probed in a throwaway fork, with
  `sys.modules` rolled back. Guard: `test_probe_does_not_pass_submodules_a_failed_import_left_behind`.
- **Only library modules are candidates** (stdlib/site-packages). Guard:
  `test_candidates_are_library_modules_not_yet_loaded`.
- **Failures blamed on a project file last until it changes** (`preload.blame`, `settings_blame`);
  only a library's own failures are cached as bad. Guard:
  `test_probe_blames_broken_settings_even_when_a_library_hides_the_error`,
  `test_broken_settings_do_not_keep_libraries_out_for_good`.
- **Settings that start threads keep their readers out, in one pass** (`probe_all`,
  `settings_guard`, `_Reimports`), blamed on settings; learning yields to a waiting reload.
  Guard: the `probe_all` tests in `test_preload.py`,
  `test_settings_that_start_a_thread_cost_one_more_round_not_one_per_module`,
  `test_settings_that_start_a_thread_keep_their_readers_out_until_they_change`.
- **The learned cache is keyed on what is installed (`preload.installed`), not site-packages'
  mtime**: a Docker image rebuild or a fresh virtualenv with the same packages keeps it.
  Guard: `test_the_learned_cache_survives_a_rebuild_with_the_same_packages`.
- **Every file the zygote loaded is pinned**: libraries import `settings.py` early. Guard:
  `test_editing_settings_preloaded_by_a_library_restarts_the_zygote`.
- **`NEVER_PRELOAD`**: per-process import state (django-browser-reload's `version_id`) or broken
  by fork (debugpy). Guard: `test_python_edit_ends_the_event_stream_at_once_and_changes_the_version`,
  `test_debuggers_are_never_preloaded`, `test_attaching_debugpy_survives_reloads`.

**Serving**
- **The supervisor binds the socket; nothing else closes it**: connections during any reload or
  zygote restart wait in the backlog. Guard: `test_requests_during_a_zygote_restart_wait_instead_of_failing`.
- **The child runs the project's own runserver; only the server class changes**
  (`child.inherited_server_cls`). Django puts `ThreadingMixIn` first in its MRO: override only
  methods it doesn't define. Guard: `test_server_sees_stock_argv`,
  `test_runserver_output_and_env_match_stock` (`RUN_MAIN`).
- **A replaced child drains, it isn't killed**; busy from accept; streaming responses aren't busy.
  Guard: `test_a_request_in_flight_during_a_reload_finishes`,
  `test_python_edit_ends_the_event_stream_at_once_and_changes_the_version`,
  `test_requests_during_a_reload_wait_instead_of_failing` (race: ~2 runs in 5).
- **The child exits when its zygote dies**. Guard: `test_child_exits_when_the_zygote_dies`.
- **Once shutdown starts, more SIGINTs and SIGTERMs are ignored until the process is gone**, in the
  supervisor and the child: one Ctrl-C can arrive twice (`uv run`, `just`), and the zygote sends
  SIGTERM to a child that Ctrl-C already ended. Guard:
  `test_a_repeated_signal_does_not_interrupt_the_shutdown`,
  `test_ctrl_c_does_not_interrupt_the_servers_exit`,
  `test_stopping_again_after_an_interrupted_stop_finishes_the_job`.
- **Idle pending connections are closed at fork**. Guard:
  `test_an_idle_connection_does_not_get_the_503_meant_for_requests`.
- **Non-socketserver runservers are refused** (`EXIT_UNSUPPORTED`, passed on). Guard:
  `test_a_runserver_with_its_own_server_stops_with_a_clear_message`.
- **A failed child's stderr is shown on the 503, to the same machine only**. Guard:
  `test_a_crash_shows_its_error_in_the_browser_and_recovers`, `test_a_failed_system_check_shows_in_the_browser`.
- **HTTPS (`--cert-file`): the handshake never runs in the thread that accepts, nor blocks the
  zygote**: browsers open connections and send nothing. Guard:
  `test_an_idle_connection_does_not_hold_up_others`, `test_the_error_page_is_https_too`.
- **Interpreter flags (`-u`, `-W`, `-X`) are passed on** (`interpreter_flags`). Guard:
  `test_python_u_makes_a_print_in_a_view_show_at_once` (the harness sets `PYTHONUNBUFFERED=1`
  unless told not to).
- **Without `os.fork`, `dev` runs stock runserver in-process**. Guard:
  `test_without_fork_dev_runs_stock_runserver_in_this_process`.

**Reloading like stock** (`supervisor.plan`)
- **Imported modules restart; `autoreload_started` files go to the child for `file_changed`**,
  as the receiver registered them; unhandled ones ask for a reload. Guard:
  `test_a_watched_file_no_receiver_handles_restarts_the_server`, the browser-reload and template tests.
- **Modules imported during a request are watched** (`report_new_modules`). Guard:
  `test_a_module_first_imported_by_a_request_reloads_when_edited`.
- **Code outside the project is watched**: editable roots get events, other loaded files are
  polled. Guard: `test_code_outside_the_project_reloads_like_stock`.
- **`.env`, `.env.*` and `--watch` paths restart the zygote**: settings may read them. Guard:
  `test_dotenv_edits_restart_with_new_settings`, `test_watch_option_restarts_on_files_outside_the_project`.
- **Library files are stat-polled on quiet ticks, never between a change and its reload**;
  the list is rebuilt only when a state file is rewritten. Guard:
  `test_library_files_are_polled_on_quiet_ticks_not_before_a_reload`,
  `test_external_files_are_recomputed_only_when_a_state_file_is_rewritten`. A file first polled
  counts as changed if modified after the server was forked. Guard:
  `test_a_library_file_edited_after_the_server_loaded_it_counts_when_first_polled`,
  `test_code_outside_the_project_reloads_like_stock` (Linux).
- **Package changes start a fresh zygote once site-packages settles**. Guard:
  `test_installing_a_package_starts_a_fresh_zygote`.
- **A changed `.py` file's bytecode is deleted first**. Guard:
  `test_a_same_size_edit_within_the_same_second_is_not_served_stale`.
- **The cache and state dirs are never watched**. Guard:
  `test_cache_writes_are_not_changes_even_when_the_project_watches_everything`.
- **A save that changes nothing doesn't reload**, except while the server is down; only files
  `plan` would act on are hashed; untouched ctimes are no event. Guard:
  `test_a_save_that_changes_nothing_does_not_reload`, `test_while_the_server_is_down_any_save_retries`,
  `test_only_files_that_could_reload_something_are_read`, `test_events_for_files_nobody_changed_are_not_saves`,
  `test_content_hashes_do_not_trust_an_edit_that_set_its_mtime_back`.

**Warm server** (`Zygote.spawn_warm`)
- **`DJ_SPRY_WARM=0` turns it off and every reload is cold**: the README's fix for debugpy and
  schedulers. Guard: `test_attaching_debugpy_survives_reloads` (runs with it off).
- **Set up ahead, never forked from**: its `ready()` threads are fine. Guard:
  `test_every_server_is_forked_from_the_zygote_never_from_a_warm_one`.
- **Used only if nothing it read changed**: `touched` events first, ctime second; files it
  didn't find count once they appear. Guard: `test_a_change_event_makes_a_warm_server_stale_whatever_the_timestamps_say`,
  `test_the_warm_server_serves_a_view_edit_but_not_after_a_file_it_read_changed`,
  `test_files_the_warm_server_did_not_find_only_count_once_they_appear`.
- **Its output is held back until it serves**. Guard: `test_a_warm_server_holds_back_its_setup_output_until_it_serves`.
- **Its `ready()` threads are mentioned once; two identical failures turn it off**. Guard:
  `test_threads_ready_starts_in_a_warm_server_are_mentioned_once`,
  `test_a_warm_server_that_keeps_failing_the_same_way_is_given_up_quietly`.
- **Connections it opened are closed at serving only if dead**. Guard:
  `test_connections_opened_ahead_are_closed_only_if_they_died`.

**Speedups reuse results, never change them** (`speedups.py`)
- URL memo hands out copies. Guard: `test_url_memo_hands_out_fresh_objects`.
- Migrations check skipped only while its inputs are unchanged, its output replayed exactly
  (colored or not), and only Django's own check. Guard:
  `test_migration_check_is_skipped_only_while_nothing_changed`,
  `test_the_migrations_warning_is_replayed_exactly_and_never_in_other_colors`,
  `test_a_projects_own_migration_check_always_runs`.

The supervisor may use threads (watchfiles does). Processes talk through one-line commands on a
pipe and atomically written JSON files in the state dir (`state.py`).

## Weak spots in the tests

- `test_requests_during_a_reload_wait_instead_of_failing` is weaker than its name: the mutation
  tried (child binds its own socket) broke startup instead; busy-from-accept fails ~2 runs in 5.
- SIG_IGN after the first SIGTERM is not caught: the second SIGTERM usually coalesces with the first.
- `main()`'s `stopping` flag is not caught: without it only a signal in the instant before SIG_IGN
  is set gets through. Without SIG_IGN, or without both, the tests fail.
- `test_editing_a_template_does_not_restart` was mutation-checked before templates went through
  `file_changed`; not rechecked since.
