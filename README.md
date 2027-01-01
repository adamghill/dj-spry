<h1 align="center">dj-spry</h1>
<p align="center"><em>A nimbler Django dev server that reloads before you can cmd-tab.</em> 🏃</p>
<p align="center"><a href="https://pypi.org/project/dj-spry/"><img alt="PyPI" src="https://img.shields.io/pypi/v/dj-spry"></a></p>

A Django development server that reloads in a fraction of the time compared to stock Django `runserver`.

[Requisite xkcd comic](https://xkcd.com/303/)

![Compiling](https://imgs.xkcd.com/comics/compiling.png)

Note: this library was made with the help of AI/LLMs, although I wouldn't call it vibe-coded. In any event, if that offends your sensibilities, feel free to not use it. 😎

## How?

- Each reload is forked from a process that has already imported Django and installed libraries, only re-loading your custom project's code.
- The next server is also set up ahead (settings, apps, models, every `ready()`, a database connection) in a separate process, so most code changes only wait for the bare minimum.

```bash
uv add dj-spry
```

OR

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

Then, instead of `python manage.py runserver`, use:

```bash
python manage.py dev  # takes the same arguments as runserver
```

## Additional Options

| option | description |
|---|---|
| `--watch PATH` | restart when this file, or anything under a directory, changes. Repeatable. Useful for any files outside the project, like a shared `../.env` |
| `--exclude MODULE` | never preload this module or its submodules |
| `--no-preload` | fork from a bare interpreter without preloading any modules |
| `--cert-file PATH` | serve HTTPS with this certificate (see "HTTPS" below) |
| `--key-file PATH` | the certificate's private key, if it isn't in the same file |

Environment variables can also be used to configure dj-spry:

| variable | setting | description |
|---|---|---|
| `DJ_SPRY_WARM` | `0`/`1` | Set up the next server ahead (settings, apps, models, `ready()`, a database connection) while the current one serves. On by default; `0` turns it off. |

## Features

* **No connection refused during reloads:** the supervisor binds the socket once and every fork inherits it.
* **No dropped requests during reloads:** old forks finish in-progress requests while new ones start.
* **No reload for a save that changes nothing:** `dj-spry` keeps a hash of each file's contents in memory and skips saves with no changes.
* **No stale bytecode:** prevent running old .pyc files.
* **Cached reversed URLs:** Django turns every URL regex into reverse-lookup templates; `dj-spry` memoizes them for use by the next fork.
* **Unapplied-migrations check is skipped when possible:** skip unless one of these has changed: migration files (names, sizes, mtimes), the rows in `django_migrations`, the default database's settings, or the Django version. Its unapplied-migrations warning, if any, is shown again on each reload, as stock shows it.
* **Environment files:** updating `.env` and `.env.*` files in the project reload as expected since settings may read them.
* **Integrates with other libraries:** packages that override the `runserver` command like `django.contrib.staticfiles`, `whitenoise.runserver_nostatic`, `django-livereload-server`, etc. all work as expected. Note: the `daphne` `runserver` is not supported.
* **Installing packages works as expected:** any install, upgrade or uninstall reloads the server as expected.
* **Code outside the project:** editable installs and code on `PYTHONPATH` reload the server as expected.

## HTTPS

Create a certificate that your browser trusts with [mkcert](https://github.com/FiloSottile/mkcert):

```bash
mkcert -install
mkcert -cert-file dev.pem -key-file dev.pem localhost 127.0.0.1
python manage.py dev --cert-file dev.pem
```

Then go to `https://localhost:8000`. The browser shows a warning for any address that isn't in the `mkcert` command, like `0.0.0.0` or the computer's IP address: add the ones you open. `request.is_secure()` is `True`, and the server only answers HTTPS. `dev.pem` holds the certificate and its private key, so don't commit it. If yours are in two files, add `--key-file`.

## Measured

Example project (`example/`: admin, DRF, django-ninja), Django 6.1, Python 3.14, macOS.
`bench/reload.py`: time from saving a file to the new response being served.

| server | edit a view (median of 10) | edit `settings.py` |
|---|---|---|
| stock `runserver` (StatReloader) | 1190 ms | 1270 ms |
| stock + django-watchfiles | 450–500 ms | 400–490 ms |
| **dj-spry** | **53–63 ms** | ~430 ms |

The saving per reload is the import time of Django and your libraries, so it grows with the project's dependencies.

## Preventing threads

Settings that start threads (e.g. `sentry_sdk.init()` in `settings.py`) keep every library module that reads settings at import out of the preloader, because it cannot have any threads when it forks. `dj-spry` warns if that is the case:

```
dj-spry: config/settings.py:479, 526 start threads (opentelemetry, sentry_sdk), so 233 library modules that read settings at import can't be preloaded: each reload imports them again. ...
```

They can be moved to an `AppConfig.ready()` instead.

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

List the app first so it runs first:

```python
# settings.py

INSTALLED_APPS = ["config.apps.ObservabilityConfig", ...]
SENTRY_DSN = env("SENTRY_DSN", default="")
```

## Background work started in `ready()`

The next server is set up ahead while the current one serves (see "How?" and `DJ_SPRY_WARM`), so code in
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

* No speedup or HTTPS on Windows (needs `os.fork`): `dev` runs the stock `runserver` there. WSL works; keep the project in the Linux filesystem, not under `/mnt/c`, where changes are polled.
* Settings that start threads slow reloads down; see "Preventing threads" above.
* Libraries that start a thread when imported aren't preloaded. `--exclude MODULE` keeps any other module out; `--no-preload` turns preloading off.
* State a preloaded library creates at import (a random ID, a start time, the hash seed) is shared by every server instead of new each reload. Use `--exclude` for a library that needs it fresh.
* Signal receivers and system checks from preloaded libraries are registered before the project's, which can change their order.
* Code in `settings.py` may run once per preloader rather than once per server; put per-server code in `AppConfig.ready()`.
* `ready()` runs in the next server ahead of time, so background work started there runs twice for a while; see "Background work started in `ready()`" above. That work is wasted when the next server is thrown away (after a model or `admin.py` edit).
* Editing a preloaded file (e.g. `settings.py`) restarts the preloader, so it costs about as much as stock with django-watchfiles.
* `watch_dir` folders outside the project aren't watched.
* A `file_changed` receiver can't stop a reload caused by a Python change.
* A custom `runserver` with its own default port or address isn't honored; pass the address to `dev`.
* `SERVER_NAME` is looked up once per run instead of once per reload.
* Docker bind mounts may not deliver file events; set `WATCHFILES_FORCE_POLLING=1`.
* On Linux, a large project (e.g. with `node_modules`) may hit the inotify watch limit. Untested.
* Tested on macOS and Linux with Python 3.11–3.15 and Django 5.2–6.1.

## Development

See `AGENTS.md`.

## License

MIT
