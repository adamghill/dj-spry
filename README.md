# dj-spry

A Django development server that reloads in a fraction of the time compared to `runserver`.

## How?

- Each reload is forked from a process that has already imported Django and installed libraries, so only your custom project code is re-loaded.
- Once a server is up, the libraries it imported are preloaded for the next reload, in the preloader process: the server is already serving.
- The next server is also set up ahead (settings, apps, models, every `ready()`, a database connection) in a separate process, so a view edit only waits for the system checks and your URLs and views.


```bash
pip install dj-spry
```

```python
# settings.py

INSTALLED_APPS = [
    "dj_spry",
    # ... your other apps
]
```

```bash
python manage.py dev  # takes the same arguments as runserver
```

`dev` has its own options too:

| option | description |
|---|---|
| `--watch PATH` | restart when this file, or anything under a directory, changes. Repeatable. Useful for any files outside the project, like a shared `../.env` |
| `--exclude MODULE` | never preload this module or its submodules |
| `--no-preload` | fork from a bare interpreter without preloading any modules |

## Measured

Example project (`example/`: admin, DRF, django-ninja), Django 6.1, Python 3.14, macOS.
`bench/reload.py`: time from saving a file to the new response being served.

| server | edit a view (median of 10) | edit `settings.py` |
|---|---|---|
| stock `runserver` (StatReloader) | 1190 ms | 1270 ms |
| stock + django-watchfiles | 450–500 ms | 400–490 ms |
| **dj-spry** | **53–63 ms** | ~360 ms |

The saving per reload is the import time of Django and your libraries, so it grows with the project's dependencies.

## Features

* **No connection refused during reloads:** the supervisor binds the socket once and every fork inherits it.
* **No dropped requests during reloads:** old forks finish in-progress requests while new ones start.
* **No reload for a save that changes nothing:** dj-spry keeps a hash of each file's contents in memory and skips saves that leave them the same.
* **Installing packages works as expected:** any install, upgrade or uninstall starts a fresh preloader once site-packages has stopped changing.
* **No stale bytecode:** prevent two same-size edits within a second from running old .pyc files.
* **Cached reversed URLs:** Django turns every URL regex into reverse-lookup templates; with many `ModelAdmin`s that is thousands of patterns. `dj-spry` memoizes them for use by the next fork.
* **Unapplied-migrations check is skipped when possible:** it is skipped when nothing it depends on changed since a check that found nothing: migration files (names, sizes, mtimes), the rows in `django_migrations`, and the default database, `INSTALLED_APPS`, `AUTH_USER_MODEL` and `MIGRATION_MODULES` settings.
* **Environment files:** `.env` and `.env.*` files in the project start a new preloader (settings may read them) when they change.
* **Works with other libraries:** packages that override the `runserver` command and keep Django's server work as expected: `django.contrib.staticfiles`, `whitenoise.runserver_nostatic`, `django-livereload-server`, etc. daphne's (and channels') `runserver` runs its own server, which `dev` doesn't support: it stops with a message saying to use `runserver`.
* **Setup done ahead:** the next server runs `django.setup()` before you save. It is used only if no project file it read has changed since; otherwise the reload works as before and logs why. `DJ_SPRY_WARM=0` turns this off.

## Settings that start threads

Settings that start threads (e.g. `sentry_sdk.init()` in `settings.py`) keep every library module that reads settings at import out of the preloader, because the preloader must not have threads when it forks. `dj-spry` warns if that is the case:

```
dj-spry: config/settings.py:479, 526 start threads (opentelemetry, sentry_sdk), so 233 library modules that read settings at import can't be preloaded: each reload imports them again. ...
```

They can be moved to an `AppConfig.ready()` instead. List the app first so it runs first:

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

## Background work started in `ready()`

The next server is set up ahead while the current one serves (see "Features"), so code in
`AppConfig.ready()` runs in both at once, `RUN_MAIN` set in each. For most threads that is
harmless: error reporters and tracing exporters just have a second idle sender. A job
scheduler or queue worker started there would run its jobs twice. dj-spry can't tell these
apart, so the first time it sees threads started in `ready()` it says which packages started
them:

```
dj-spry: threads started in ready() (apscheduler) also run in the next server, set up ahead while this one serves. If running twice matters (a job scheduler, a queue worker), set DJ_SPRY_WARM=0.
```

Set `DJ_SPRY_WARM=0` to turn setting servers up ahead off; reloads then take the setup time again.

## Debugging

Use `manage.py runserver` for `breakpoint()` and for IDEs that launch the server under their debugger (PyCharm, VS Code). Those debuggers load themselves into every process, the preloader included, and start threads there; the preloader must not have threads when it forks. (Untested; expect it to break.)

Attaching to `dev` with debugpy works from an `AppConfig.ready()` (`RUN_MAIN` is set in the server process, as in stock), with the setup-ahead server turned off: `DJ_SPRY_WARM=0 python manage.py dev`. Otherwise the next server runs `ready()` while the current one still holds the debugger's port.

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

The debugger has to reconnect after each reload, as with stock.

## Known limitations

* Unix only (`os.fork`); elsewhere `python -m dj_spry` runs stock `runserver`.
* If your settings start a thread, see "Settings that start threads" above. Learning in the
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
  address is given: the socket is bound with stock's defaults. Pass the address to `dev`.
* An edit to a zygote-loaded file costs about as much as a stock restart.
* The setup-ahead server runs `ready()` before the change it serves, and is thrown away when a
  file it read changes (a model, `admin.py`): its `ready()` work (e.g. starting Sentry) then
  ran for nothing. What it prints during setup is held back and printed when it starts serving.
  Projects whose models or `admin.py` import their views gain nothing from it on view edits.
* In Docker, a bind-mounted project may not deliver file events to the container; set
  `WATCHFILES_FORCE_POLLING=1` to poll instead.
* On Linux, watching registers every folder in the project with the OS, ignored ones such as
  `node_modules` included, and a large tree may reach the inotify watch limit
  (`fs.inotify.max_user_watches`). Untested.
* Tested on macOS with Python 3.14 and Django 6.1 only. Not yet on Linux or other versions.

## Development

See `AGENTS.md`.
