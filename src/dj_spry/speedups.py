"""Work a server child can skip or reuse, kept in the per-project cache between reloads and runs.

Both keep stock's results exactly; they only avoid recomputing them.

* ``UrlMemo``: Django's URL resolver turns every URL regex into reverse-lookup templates
  (``django.utils.regex_helper.normalize``) the first time anything reverses a URL, after
  every reload. The result depends only on the pattern text, and admin repeats the same
  patterns for each model. Results are memoized, and saved for the next server process.
* ``MigrationCheckCache``: runserver's unapplied-migrations check imports every migration
  file. Its result depends only on the migration files, the applied-migrations table and a
  few settings; when none of those changed since the last check, the check is skipped and
  what it printed (the unapplied-migrations warning, or nothing) is printed again.
"""

import hashlib
import importlib.util
import json
import os
import sys
import threading

CACHE_DIR = ".dj_spry_cache"  # in the project, like .pytest_cache; never committed or backed up
_MARKERS = {
    ".gitignore": "# Created by dj-spry automatically.\n*\n",
    "CACHEDIR.TAG": (
        "Signature: 8a477f597d28d172789f06886806bc55\n"
        "# This file is a cache directory tag created by dj-spry.\n"
        "# For information about cache directory tags, see https://bford.info/cachedir/\n"
    ),
}


def cache_path(project_dir, name):
    """A cache file for this project and interpreter (two virtualenvs on one project don't share).

    In ``.dj_spry_cache/`` in the project; in ``~/.cache/dj-spry/`` (``$XDG_CACHE_HOME``)
    if the project directory isn't writable.
    """
    exe = hashlib.sha1(sys.executable.encode(), usedforsecurity=False).hexdigest()[:16]
    if os.access(project_dir, os.W_OK):
        return os.path.join(project_dir, CACHE_DIR, f"{exe}{name}")
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    key = hashlib.sha1(
        f"{os.path.realpath(project_dir)}|{sys.executable}".encode(), usedforsecurity=False
    ).hexdigest()[:16]
    return os.path.join(base, "dj-spry", f"{key}{name}")


def _prepare(directory):
    """Create the cache directory.

    In a project, its markers first, so git never sees a cache file.
    """
    os.makedirs(directory, exist_ok=True)
    if os.path.basename(directory) != CACHE_DIR:
        return
    for name, text in _MARKERS.items():
        try:
            with open(os.path.join(directory, name), "x") as f:
                f.write(text)
        except FileExistsError:
            pass


def write_json(path, data):
    """Write atomically; errors are ignored (a cache that can't be written is just not used)."""
    try:
        _prepare(os.path.dirname(path))
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class UrlMemo:
    """A memoizing stand-in for ``regex_helper.normalize``, loaded and saved lazily."""

    def __init__(self, path, normalize, version):
        self.path, self.normalize, self.version = path, normalize, version
        self.lock = threading.Lock()
        self.saved = None  # results loaded from the file, by pattern
        self.used = {}  # results this process asked for: what the next file holds
        self.dirty = False

    def __call__(self, pattern):
        with self.lock:
            if self.saved is None:
                data = _read_json(self.path)
                ok = isinstance(data, dict) and data.get("django") == self.version
                self.saved = data.get("patterns", {}) if ok else {}
            result = self.used.get(pattern)
            if result is None:
                result = self.saved.get(pattern)
                if result is None:
                    result = [[s, list(p)] for s, p in self.normalize(pattern)]
                self.used[pattern] = result
                self.dirty = True
        # Fresh objects each call, shaped like normalize()'s: callers never share them.
        return [(s, list(p)) for s, p in result]

    def save(self):
        """Write the patterns this process used, if any are new. Called after a response."""
        with self.lock:
            if not self.dirty:
                return
            self.dirty = False
            data = {"django": self.version, "patterns": dict(self.used)}
        write_json(self.path, data)


url_memo = None


def install_url_memo(project_dir):
    """Route Django's URL normalization through a ``UrlMemo``. Call before the URLconf loads."""
    global url_memo
    import django
    from django.urls import resolvers
    from django.utils import regex_helper

    url_memo = UrlMemo(
        cache_path(project_dir, "-urls.json"), regex_helper.normalize, django.__version__
    )
    regex_helper.normalize = url_memo  # ty: ignore[invalid-assignment] - a monkeypatch
    resolvers.normalize = url_memo  # ty: ignore[invalid-assignment] - resolvers imported the name
    return url_memo


def save_url_memo():
    if url_memo is not None:
        url_memo.save()


def migration_key():
    """What the unapplied-migrations check depends on, hashed; None if it can't be read."""
    import django
    from django.apps import apps
    from django.conf import settings
    from django.db import DEFAULT_DB_ALIAS, connections
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.recorder import MigrationRecorder

    h = hashlib.sha1(usedforsecurity=False)
    db = settings.DATABASES.get(DEFAULT_DB_ALIAS, {})
    parts = [
        django.__version__,
        [str(db.get(k)) for k in ("ENGINE", "NAME", "HOST", "PORT")],
        list(settings.INSTALLED_APPS),
        str(getattr(settings, "AUTH_USER_MODEL", "")),
        sorted(
            (str(k), str(v))
            for k, v in (getattr(settings, "MIGRATION_MODULES", None) or {}).items()
        ),
    ]
    h.update(json.dumps(parts).encode())
    for app in apps.get_app_configs():
        module, _ = MigrationLoader.migrations_module(app.label)
        if module is None:
            continue
        try:
            spec = importlib.util.find_spec(module)
        except (ImportError, ValueError):
            spec = None
        locations = spec.submodule_search_locations if spec is not None else None
        for d in locations or []:
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                if e.name.endswith(".py"):
                    st = e.stat()
                    h.update(f"{e.path}\0{st.st_mtime_ns}\0{st.st_size}\n".encode())
        h.update(f"{app.label}:{module}:{bool(spec)}\n".encode())
    connection = connections[DEFAULT_DB_ALIAS]
    table = connection.ops.quote_name(MigrationRecorder.Migration._meta.db_table)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT app, name FROM {table} ORDER BY id")  # noqa: S608 - Django's own table, quoted
            for app, name in cursor.fetchall():
                h.update(f"{app}.{name}\n".encode())
    except Exception:  # noqa: BLE001 - no table yet, no database: let the stock check decide
        return None
    return h.hexdigest()


class MigrationCheckCache:
    """Wraps a runserver command's ``check_migrations``; ``self.skipped`` says what happened.

    Only Django's own check: a project's override may print what depends on other inputs.
    """

    def __init__(self, project_dir):
        self.path = cache_path(project_dir, "-migrations.json")
        self.skipped = None

    def install(self, cmd):
        from django.core.management.base import BaseCommand

        if getattr(type(cmd), "check_migrations", None) is not BaseCommand.check_migrations:
            return
        stock = cmd.check_migrations

        def check_migrations():
            key = migration_key()
            if key is not None:
                # Escape codes are part of what was printed: never replay them to a plain terminal.
                key = f"{key}:{'color' if cmd.style.NOTICE('x') != 'x' else 'plain'}"
            saved = _read_json(self.path) or {}
            if (
                key is not None
                and saved.get("key") == key
                and isinstance(saved.get("writes"), list)
            ):
                self.skipped = True
                for args, kwargs in saved["writes"]:
                    cmd.stdout.write(*args, **kwargs)
                return
            self.skipped = False
            writes = []
            stdout = cmd.stdout
            original_write = stdout.write

            def write(*args, **kwargs):
                writes.append([list(args), kwargs])
                return original_write(*args, **kwargs)

            stdout.write = write
            try:
                stock()  # if it raises, nothing is saved
            finally:
                stdout.write = original_write
            if key is not None:
                try:
                    data = json.loads(json.dumps({"key": key, "writes": writes}))
                except (TypeError, ValueError):  # a style function, say: can't be replayed
                    return
                write_json(self.path, data)

        cmd.check_migrations = check_migrations
