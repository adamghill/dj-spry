# dj-spry

A Django development server that reloads in a fraction of the time `runserver` takes.
Each reload is forked from a process that has already imported Django and your libraries,
so only your project code is loaded again. Status: **prototype**.

```bash
pip install -e .
# settings.py: INSTALLED_APPS += ["dj_spry"]
python manage.py dev                 # same arguments as runserver
```

`dev` takes its own options too, anywhere among runserver's:

| option | |
|---|---|
| `--watch PATH` | restart (new zygote and server) when this file, or anything under this directory, changes. Repeatable. For config your settings read from outside the project, like a shared `../.env`. |
| `--exclude MODULE` | never preload this module or its submodules |
| `--no-preload` | fork from a bare interpreter |

## Measured

Example project (`example/`: admin, DRF, django-ninja), Django 6.1, Python 3.14, macOS.
`bench/reload.py`: time from saving a file to the new response being served.

| server | edit a view (median of 10) | edit `settings.py` |
|---|---|---|
| stock `runserver` (StatReloader) | 1190 ms | 1270 ms |
| stock + django-watchfiles | 450–500 ms | 400–490 ms |
| **dj-spry** | **~100 ms** | 380–480 ms |

Ranges are three runs on the example project (macOS). Stock pays the detection delay
(StatReloader polls once a second) plus a full interpreter start; django-watchfiles removes the
first; dj-spry also removes most of the second. Of dj-spry's ~100 ms, about 40 is noticing the
change (watchfiles, macOS) and about 40 is the new child: `django.setup()`, system checks, the
migrations check. A `settings.py` edit restarts the zygote, so it costs the same as
stock + django-watchfiles. The saving per reload is the import time of Django and your libraries,
so it grows with the project's dependencies.

## How it works

```
supervisor (watches files,  --"fork" / "learn" / "changed" / "exit"-->  zygote
 holds the listening socket)                                           | has Django + libraries imported
                                                                       | never calls django.setup()
                                                                       v fork() per reload
                                                                     server child: django.setup(),
                                                                     then the project's own runserver
                                                                     command with --noreload
```

The zygote is shown as "preloader" in the log.

* **The child runs stock `runserver`** (staticfiles' override included) with one change: its
  server class adopts the inherited socket instead of binding. System checks, the migrations
  warning, the banner, `RUN_MAIN=true`, `sys.argv` (`manage.py runserver ...`) and static
  files all behave as stock.
* **The zygote learns what to preload.** Each child reports the modules it imported. Library
  modules (stdlib or site-packages, never project code) are imported in a throwaway fork first;
  only the ones that import cleanly before `django.setup()` and start no thread are then imported
  in the zygote. A failed import can leave registrations behind, so the zygote never runs one.
  What was learned is cached for the next start (see "Cache" below).
* **Changes are classified like stock does.** A module the child imported -> new child. Any
  file the *zygote* has loaded -> new zygote. That covers `settings.py` when a library reads
  settings at import time (django-ninja does). Files watched through Django's autoreload
  signals (see below) go back to the child. Other files are ignored while the server is up;
  any `.py` restarts it while it is down.
* **Django's autoreload signals work as under stock.** The child sends `autoreload_started`,
  so receivers can register what to watch (`watch_dir`, `extra_files`). On a change to one of
  those files it sends `file_changed`, and only restarts if no receiver handles it. Django
  uses this to reset template loaders and translations without a restart. django-browser-reload
  uses it to refresh the browser on template and static file changes; the example project uses it.
* **No "connection refused" during a reload.** The supervisor binds the socket once and every
  zygote and child inherits it, so requests made during a reload, even one that starts a new
  zygote, wait for the new child. If the child dies (a syntax error, a failed system check), the zygote answers
  `503` with the error as the terminal showed it, exception line first. Browsers get a page
  that reloads itself once the server is back; other clients get plain text. The error is
  shown only to requests from the same machine, so a server on `0.0.0.0` doesn't hand
  tracebacks to the network.
* **No dropped requests either.** The old child stops accepting and finishes the requests it
  has in progress (up to 2 s) while the new one starts; stock kills them. Streaming responses
  other than files (server-sent events, like browser-reload's) are not waited for, so a
  browser on one reconnects to the new child at once. A child also exits when its zygote dies,
  so none is left serving old code.
* **A broken `settings.py` doesn't stick.** When a library fails to preload because a project
  file is broken (django-ninja reads settings at import time), it is kept out only until that
  file changes. Only failures of the library's own (it needs `django.setup()`) are cached. The
  cache is dropped when a package is installed, upgraded or removed.
* **Installing packages while it runs works as under stock.** A new package is importable at
  once. Upgrading or removing a preloaded one restarts the zygote (its files are watched).
  Any install, upgrade or uninstall also starts a fresh zygote once site-packages has been
  quiet for a second: stock's next restart is a new interpreter, which reads new `.pth` files
  (editable installs) and lets libraries re-check optional dependencies (DRF's `compat`
  looks for `markdown` at import time).
* **Saving without changes doesn't reload.** Stock reloads on any mtime change; dj-spry keeps a
  content hash (16 bytes) of the project files each server loaded, taken when it reports, of
  dotenv files and `--watch` paths at startup, and of any other watched file (templates,
  static) from its first change, and logs `saved unchanged; not reloading` instead. While the server is down (it crashed), any save retries, as in stock.
* **No stale bytecode.** Python trusts a `.pyc` while the source's mtime, in whole seconds,
  and size are unchanged, so under stock two same-size edits within a second (`v1` -> `v2`
  -> `v3`) can run the older code. dj-spry deletes a changed file's `.pyc` before reloading.
* **URL reversing doesn't start from scratch after a reload.** The first `reverse()` or
  `{% url %}` after a reload makes Django turn every URL regex into reverse-lookup templates;
  with many ModelAdmins that is thousands of patterns. The results depend only on the pattern
  text, so the child memoizes them and saves the ones it used to the cache for the next child.
* **The unapplied-migrations check is skipped while nothing it depends on changed:** the
  migration files (names, sizes, mtimes), the rows in `django_migrations`, and the default
  database, `INSTALLED_APPS`, `AUTH_USER_MODEL` and `MIGRATION_MODULES` settings. Skipped only
  after a check that found nothing to report, so the warning shows exactly when stock shows it.

## Cache

What dj-spry learns (modules worth preloading, URL lookups, the last clean migrations check)
is kept in `.dj_spry_cache/` in the project, like `.pytest_cache/`: a few small JSON files per
interpreter, so two virtualenvs on one project don't share. The folder holds its own
`.gitignore` (`*`), so it is never committed, and a `CACHEDIR.TAG`, so backup tools skip it.
Delete it any time; dj-spry relearns on the next start. If the project directory isn't
writable, the cache goes to `~/.cache/dj-spry/` (`$XDG_CACHE_HOME`) instead. dj-spry's file
watcher ignores the folder, and its state directory, even if a receiver watches the whole
project.

## Environment files

`.env` and `.env.*` files in the project (`.env.local`, `.env.production`, `.env.keys`:
dotenvx's naming) restart the server with a new zygote when they change or appear. Stock
doesn't watch them, but its next restart re-runs `settings.py`; dj-spry's zygote may hold
settings loaded before the change, so without this an edit to `.env` would be ignored until
dj-spry was restarted. Dotenv files outside the project directory need `--watch`.

## Apps that override `runserver`

`dev` runs whichever `runserver` command your project has, and replaces only its server, so
overrides that keep Django's server work: `django.contrib.staticfiles`,
`whitenoise.runserver_nostatic`, django-livereload-server. An override with its own server
doesn't: daphne's (also what channels uses) stops `dev` with a message saying so. Use
`manage.py runserver` for those projects. django-extensions' `runserver_plus` is a separate
command; `dev` doesn't use it.

`dev` doesn't replace `runserver`: it stays available as a fallback.

## Settings that start threads

`sentry_sdk.init()`, `logfire.configure()` and other observability SDKs start background
threads. Called from `settings.py`, they keep dj-spry from loading your settings ahead of
time, because the preloader must not have threads when it forks. So every library module
that reads settings when imported (django-ninja, unfold, allauth and many more) is imported
again on each reload. dj-spry says so, with the lines that start them:

```
dj-spry: config/settings.py:479, 526 start threads (opentelemetry, sentry_sdk), so 233 library modules that read settings at import can't be preloaded: each reload imports them again. ...
```

Start them in an `AppConfig.ready()` instead, and keep their configuration in settings.
`ready()` runs in every process that serves or works (`runserver`, `dev`, gunicorn workers,
management commands) before any request. List the app first so it runs before the other
apps' `ready()`:

```python
# config/apps.py
from django.apps import AppConfig


class ObservabilityConfig(AppConfig):
    name = "config"
    label = "observability"

    def ready(self):
        from django.conf import settings

        if settings.SENTRY_DSN:
            import sentry_sdk

            sentry_sdk.init(dsn=settings.SENTRY_DSN, ...)
```

```python
# settings.py
INSTALLED_APPS = ["config.apps.ObservabilityConfig", ...]
SENTRY_DSN = env("SENTRY_DSN", default="")
```

The one difference: errors raised while Django loads apps, before `ready()` runs, don't reach
Sentry. A change to the settings file starts a fresh preloader that tries those modules again.

## Debugging

`breakpoint()` and stepping through code from an IDE: use `manage.py runserver`. IDEs that
launch the server under their debugger load it into every child process, and the debugger
starts threads; the zygote must stay single-threaded. (Untested; expect it to break.)

To attach a debugger to `dev`, start debugpy in the server process yourself. `RUN_MAIN` is set
there, as in stock's server process. Put it in an `AppConfig.ready()`, not in `settings.py`: a
library may have loaded settings in the zygote, which doesn't run them again for each server.

```python
def ready(self):
    if os.environ.get("RUN_MAIN"):
        import debugpy

        for _ in range(50):  # the previous server may still be finishing a request
            try:
                debugpy.listen(("127.0.0.1", 5678))
                break
            except RuntimeError:
                time.sleep(0.1)
```

The debugger has to reconnect after each reload, as with stock. The retry matters: when a
request is in progress during a reload, the old server keeps running (up to 2 s) to finish it,
and still holds the port. debugpy is never preloaded.

## Known limitations

* Unix only (`os.fork`); elsewhere `python -m dj_spry` runs stock `runserver`.
* If your settings start a thread, see "Settings that start threads" below. Learning in the
  background stops for a reload: a save never waits for it.
* A module that starts a thread at import, Python or native (counted from the OS on macOS
  and Linux), is not preloaded. One whose thread has finished by the end of the import is:
  that's safe to fork. On macOS dj-spry sets `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES` for
  the zygote, because macOS otherwise aborts a child forked from any process that ever had a
  thread once it touches an Objective-C class (proxy lookup does), and importing
  OpenTelemetry's SDK (logfire) runs a brief thread pool. Server processes take the variable
  out again, so subprocesses your code starts keep macOS's default. `--exclude MODULE` keeps
  a module out of the zygote and `--no-preload` turns preloading off.
* A library imported before `django.setup()` that silently behaves differently when apps
  aren't ready (instead of raising) would be preloaded in that state. None found so far.
  Signal receivers and system checks registered by preloaded modules are registered earlier
  than under stock, so their order relative to project registrations can differ.
* All children share the zygote's hash seed; stock gets a new one per restart. Likewise any
  state a preloaded module creates at import time (a random ID, a start time) is the
  zygote's, shared by every child. django-browser-reload relies on a per-process ID, so it is
  never preloaded (`preload.NEVER_PRELOAD`), nor is debugpy; use `--exclude` for others like it.
* Code in `settings.py` runs once in the zygote when a preloaded library loads settings, not
  again in each server, and without `RUN_MAIN` set. Code that should run once per server
  belongs in `AppConfig.ready()`.
* Directories registered through `watch_dir` outside the project (e.g. template directories in
  site-packages) aren't watched. Files added to `extra_files` are, wherever they are.
* A change to an imported module restarts without sending `file_changed`; a receiver can't
  veto that restart as it can under stock.
* `SERVER_NAME` (`socket.getfqdn()` of the address, a reverse DNS lookup taking 10+ ms on
  macOS) is looked up once per run instead of once per reload.
* A custom `runserver` with a different `default_port` or `default_addr` isn't honored when no
  address is given: the socket is bound with stock's defaults.
* An edit to a zygote-loaded file costs about as much as a stock restart.
* Tested on macOS with Python 3.14 and Django 6.1 only. Not yet on Linux or other versions.

## Development

See `AGENTS.md`.
