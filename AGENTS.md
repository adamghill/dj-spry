# AGENTS.md

dj-spry is a Django dev server: a supervisor watches files, a single-threaded *zygote* holds
framework/library imports and the listening socket, and each reload forks a *server child* that
runs the project's real `runserver --noreload`. **The rule: behave like stock runserver**, only
faster. Anything we can't prove safe to preload stays out of the zygote.

Before proposing a new approach, check `docs/adr/` for rejected and deferred ideas: a Rust
rewrite, lazy imports and overriding `runserver` have already been measured and turned down.

## Commands

```bash
just sync      # .venv with the dev group (latest Django)
just test      # ~90s, starts real servers; bytecode on (env -u PYTHONDONTWRITEBYTECODE)
just matrix    # the CI matrix (python x django) via nox + uv
just bench     # reload latency vs stock
just lint      # ruff check + format --check; `just fmt` fixes
cd example && ../.venv/bin/python manage.py dev            # try it by hand
```

Release: bump `version` in `pyproject.toml` and `__init__.py`, then push a `vX.Y.Z` tag;
`.github/workflows/release.yml` publishes to PyPI with trusted publishing.

Tests copy `example/` to a temp dir and edit files there; never edit `example/` from a test.
The cache goes in the copy's `.dj_spry_cache/`; they also set `XDG_CACHE_HOME` so the fallback
never touches `~/.cache`.

## Invariants

- **The zygote stays single-threaded and never calls `django.setup()`.** `fork()` copies only the
  calling thread; project models can only be imported after setup. Anything that starts a thread
  is excluded, and the zygote restarts (exit code 3) if one slips in.
- **No thread is alive in the zygote when it forks**, counted from the OS (`preload.os_thread_count`:
  native threads too). Threads that already finished are fine; on macOS that needs
  `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES` in the zygote (macOS checks "ever had a thread"),
  which the supervisor sets and the child removes.
- **A warm server is set up ahead and never forked from** (`Zygote.spawn_warm`): once the
  current server reports, the zygote forks the next one, which runs `django.setup()` and waits
  with its output held back. On a reload it becomes the server (threads its `ready()` methods
  start are fine), but only if no project file it read, module or not (an audit hook records
  opens), has a ctime from after its fork, and none it looked for and didn't find has appeared
  (package metadata probes files that don't exist). Library files are left out, even in a
  `.venv` inside the project. Each cold fallback logs why.
  Change events decide (the supervisor sends `touched` with every changed project file before
  forking); the ctime check is a second guard: alone, it misses same-second changes on
  1-second-timestamp filesystems and clocks that disagree (VM shares).
  After setup (and after the audit hook stops recording) it opens the default database
  connection for the migrations check; serving starts by closing connections that died. Otherwise it is killed and a cold server forked.
  Threads its `ready()` methods start run alongside the serving server's until it serves
  (a scheduler would run twice): the first time, it logs who started them (`tell_warm_threads`).
  Two setups in a row that fail the same way (ready() binds a port the serving server holds)
  turn it off for that zygote, said once.
  `DJ_SPRY_WARM=0` turns it off: every reload is cold (the README's fix for debugpy).
- **The zygote never runs an import that fails.** Candidates are imported in a throwaway fork
  first (`preload.probe`); only clean ones are imported in the zygote. Cached modules skip the
  probe, so a failure among them marks the module bad and restarts the zygote.
- **Settings that start threads keep their readers out, in one learning pass**
  (`preload.probe_all`): once a probe sees loading settings start a thread, later probes make
  settings access raise (`settings_guard`), and modules that tried, or that import one that
  was rolled back for it (`_Reimports`: its side effects stay), go to `needs_settings`,
  blamed on the settings file. Learning stops between probe rounds when a command waits.
- **Only library modules are candidates** (files under stdlib/site-packages). Project code is what
  changes between reloads.
- **Every file the zygote has loaded is pinned.** A change to one restarts the zygote, whatever
  imported it (libraries import `settings.py` early).
- **Code outside the project is watched like stock watches it.** Editable installs' source
  folders (PEP 610 `direct_url.json`, `supervisor.editable_roots`) get OS events like the project;
  other loaded files outside the project and the standard library (site-packages, `PYTHONPATH`,
  `.pth` folders) are stat-polled (`Supervisor.external_files`).
- **The supervisor binds the listening socket; zygotes and children inherit it.** Nothing
  else may close it for good, so connections made during any reload wait in the backlog.
- **The child runs the project's own runserver command.** Don't reimplement checks, banners or
  static serving; change only the server class (`child.inherited_server_cls`). Django puts
  `ThreadingMixIn` first in that class's MRO, so override only methods it doesn't define.
- **A replaced child drains; it isn't killed.** The zygote SIGTERMs it and forks the next one
  at once. The old child stops accepting, finishes requests in progress and exits.
- **Bad-module verdicts are cached only for failures of the library's own.** A failure blamed
  on a project file (`preload.blame`, `preload.settings_blame`) lasts until that file changes:
  it is pinned, and the supervisor deletes the session state when it restarts the zygote.
- **Change classification mirrors stock** (`supervisor.plan`): imported modules restart, files
  registered by `autoreload_started` receivers go to the child, which sends `file_changed` and
  asks the zygote for a replacement (request pipe) if no receiver handles them. Other files are
  ignored while serving. Paths go back to the child as the receiver registered them, not as
  realpaths: receivers compare paths.
  The child reports its modules when it starts serving and again after any request that
  imported more (an import inside a view), so those are watched too.
- **Some libraries are never preloaded** (`preload.NEVER_PRELOAD`): their import-time state
  must be new in each child (django-browser-reload's `version_id`), or they break when forked
  (debugpy: `listen()` in a child crashes).
- **A runserver whose server isn't a socketserver is refused** (`child.unsupported`): the child
  exits with `state.EXIT_UNSUPPORTED`, and the zygote and supervisor pass it on and stop.
- **Dotenv files (`.env`, `.env.*`) and `--watch` paths restart the zygote** (`supervisor.plan`):
  settings may read them, and the zygote may hold settings. `manage.py dev` takes dj-spry's own
  options out of its arguments (`dev.split_args`); the rest go to runserver.
- **A save that changes nothing doesn't reload** (`supervisor.ContentHashes`), except while the
  server is down. Files are hashed when the server that loaded them reports (dotenv and `--watch`
  files when the zygote starts), and only if they weren't modified after it was forked or
  started: it may hold the older content.
  Only files that could reload something are hashed (`plan` decides first): a database, log
  or upload written on every request is never read.
- **A change to installed packages starts a fresh zygote** (`Supervisor.check_packages`), after
  site-packages' mtime has been stable for `PACKAGES_SETTLE_SECONDS`, so no zygote starts
  mid-install.
- **Speedups reuse results, never change them** (`speedups.py`): the URL memo stores what
  `regex_helper.normalize` returned and hands out copies; the migrations check is skipped only
  when its inputs are unchanged since a check that printed nothing.
- The supervisor may use threads (watchfiles does). Communication is one-line commands on a pipe
  plus atomically written JSON files in the state dir (`state.py`).

## Mutation checks done

- Ignoring pinned files in `plan` -> `test_editing_settings_preloaded_by_a_library_restarts_the_zygote` fails.
- Restarting on template changes -> `test_editing_a_template_does_not_restart` fails (checked
  before templates went through `file_changed`; not rechecked since).
- `test_requests_during_a_reload_wait_instead_of_failing` is weaker than its name: the mutation
  tried (child binds its own socket) broke startup instead.
- Child keeps SIG_DFL for SIGTERM (no drain) -> `test_a_request_in_flight_during_a_reload_finishes` fails.
- Not counting a connection as busy from accept -> `test_requests_during_a_reload_wait_instead_of_failing`
  fails with a connection reset, but only about 2 runs in 5: it is a race.
- No zygote-death watcher in the child -> `test_child_exits_when_the_zygote_dies` fails.
- Not closing idle pending connections at fork -> `test_an_idle_connection_does_not_get_the_503_meant_for_requests` fails.
- No `sys.modules` rollback after a failed probe import -> `test_probe_does_not_pass_submodules_a_failed_import_left_behind` fails.
- No `settings_blame` -> `test_probe_blames_broken_settings_even_when_a_library_hides_the_error`
  and `test_broken_settings_do_not_keep_libraries_out_for_good` fail.
- Zygote keeps the stock-looking `sys.argv` unset -> `test_server_sees_stock_argv` fails.
- Streaming responses counted as busy -> `test_python_edit_ends_the_event_stream_at_once_and_changes_the_version` fails.
- `django_browser_reload` dropped from `NEVER_PRELOAD` -> the same test fails (same version after a reload).
- No `autoreload_started` in the child -> the browser-reload and template tests fail.
- Zygote ignores `EXIT_UNSUPPORTED` -> `test_a_runserver_with_its_own_server_stops_with_a_clear_message` fails.
- debugpy preloaded -> `debugpy.listen` crashes the child after a reload (checked by hand: no
  debugpy in the test dependencies).
- Dotenv files not restarting the zygote -> `test_dotenv_edits_restart_with_new_settings` fails.
- `--watch` paths ignored in `plan` -> `test_watch_option_restarts_on_files_outside_the_project` fails.
- No `OBJC_DISABLE_INITIALIZE_FORK_SAFETY` for the zygote -> `test_a_library_that_ran_a_thread_at_import_can_be_preloaded`
  fails on macOS (the objc abort when the reloaded child calls `getproxies()`).
- Child's stderr not saved on a failed exit -> `test_a_crash_shows_its_error_in_the_browser_and_recovers`
  and `test_a_failed_system_check_shows_in_the_browser` fail.
- `ContentHashes.untouched` never matching (events for files whose ctime hasn't moved treated as
  saves) -> `test_events_for_files_nobody_changed_are_not_saves` fails.
- `on_changes` ignoring the hashes -> `test_a_save_that_changes_nothing_does_not_reload` fails;
  filtering unchanged saves while the server is down -> `test_while_the_server_is_down_any_save_retries` fails.
- No `drop_bytecode` in `on_changes` -> `test_a_same_size_edit_within_the_same_second_is_not_served_stale` fails.
- `.dj_spry_cache` not ignored by the watcher -> `test_cache_writes_are_not_changes_even_when_the_project_watches_everything`
  fails (a restart loop). That test also caught the state dir being watched when inside the project.
- No `check_packages` in the supervisor loop -> `test_installing_a_package_starts_a_fresh_zygote` fails.
- URL memo handing out its stored lists -> `test_url_memo_hands_out_fresh_objects` fails.
- Migrations key ignoring `django_migrations` rows -> `test_migration_check_is_skipped_only_while_nothing_changed`
  fails (the `migrate shop zero` step).
- Child never asks for a reload on an unhandled file -> `test_a_watched_file_no_receiver_handles_restarts_the_server` fails.
- Never blocking settings, no thread check after a failed import, or ignoring a waiting
  reload -> the `probe_all` tests in `test_preload.py` fail; not counting re-imports of
  rolled-back modules -> `test_settings_that_start_a_thread_cost_one_more_round_not_one_per_module`
  fails (ninja's "Converter 'uuidstr' is already registered" made 40 modules bad for good).
- Probe not reporting where settings start threads (`record_thread_starts`) ->
  `test_settings_that_start_a_thread_cost_one_more_round_not_one_per_module` and
  `test_settings_that_start_a_thread_keep_their_readers_out_until_they_change` fail.
- Settings readers marked bad instead of blamed on settings ->
  `test_settings_that_start_a_thread_keep_their_readers_out_until_they_change` fails.
- Interpreter flags not passed on (`dj_spry.interpreter_flags`) -> the `manage.py dev` case of
  `test_python_u_makes_a_print_in_a_view_show_at_once` fails. The harness sets
  `PYTHONUNBUFFERED=1` unless told not to, which hid this.
- Warm server used without the ctime check (`Warm.fresh`) ->
  `test_the_warm_server_serves_a_view_edit_but_not_after_a_file_it_read_changed` fails.
- Files the warm server didn't find counted as changed -> `test_files_the_warm_server_did_not_find_only_count_once_they_appear`
  fails (every reload went cold on a real project).
- Warm server's setup output not held back -> `test_a_warm_server_holds_back_its_setup_output_until_it_serves` fails.
- No `report_new_modules` after a request -> `test_a_module_first_imported_by_a_request_reloads_when_edited` fails.
- Polling only site-packages files, or not passing editable folders to watchfiles ->
  `test_code_outside_the_project_reloads_like_stock` fails.
- `Warm.stale` ignoring `touched` -> `test_a_change_event_makes_a_warm_server_stale_whatever_the_timestamps_say`
  fails; on an HFS+ disk image, 1 of 8 edits was served stale before this, 0 of 20 after.
- Hashing every changed path -> `test_only_files_that_could_reload_something_are_read` fails.
- No `tell_warm_threads`, or telling every time -> `test_threads_ready_starts_in_a_warm_server_are_mentioned_once` fails.
- Still setting up warm servers after two identical failures -> `test_a_warm_server_that_keeps_failing_the_same_way_is_given_up_quietly` fails.
- Dropping debugpy from `NEVER_PRELOAD` -> `test_debuggers_are_never_preloaded` and
  `test_attaching_debugpy_survives_reloads` fail; the latter also fails on `DJ_SPRY_WARM=0` crashing a reload.
- SIG_DFL instead of SIG_IGN after the first SIGTERM is *not* caught reliably: the second
  SIGTERM (from the pipe closing) usually coalesces with the first.
