"""Deciding which modules the zygote may import before ``django.setup()``.

Only *library* modules are candidates: files under the interpreter's stdlib or
site-packages directories. Project code is never preloaded on purpose (it is what
changes between reloads), although a library may import some of it as a side
effect (``settings.py`` is the usual one); the supervisor treats every file the
zygote has loaded as pinned and restarts the zygote when one changes.

A candidate is first imported in a throwaway fork of the zygote (``probe``). Only
modules that import cleanly there, without starting a thread, are then imported
in the zygote itself, in the same order. A failing import can leave side effects
behind (registrations made before the exception), so the zygote never runs one.
"""

import hashlib
import importlib
import importlib.util
import json
import os
import select
import sys
import sysconfig
import threading
import time

# Imported up front on the first run, before anything has been learned.
BASE_MODULES = [
    "django",
    "django.conf",
    "django.db.models",
    "django.db.backends.base.base",
    "django.core.handlers.wsgi",
    "django.core.servers.basehttp",
    "django.core.management",
    "django.core.management.commands.runserver",
    "django.core.checks",
    "django.template.base",
    "django.template.defaulttags",
    "django.template.defaultfilters",
    "django.template.loader_tags",
    "django.template.autoreload",
    "django.forms",
    "django.urls",
    "django.http",
    "django.views.generic",
    "django.middleware.common",
    "django.middleware.csrf",
    "django.contrib.staticfiles.handlers",
]


# Libraries whose import-time state must be new in each server process, as it is under
# stock: preloaded, every child would share the zygote's copy.
NEVER_PRELOAD = [
    "django_browser_reload",  # a random version_id per process tells the browser to reload
    # debugpy and the pydevd it bundles (PyCharm's pydevd uses the same names): a copy forked
    # from the zygote crashes when the child calls debugpy.listen().
    "debugpy",
    "pydevd",
    "pydevd_file_utils",
    "pydevd_plugins",
    "pydevd_tracing",
    "pydevconsole",
    "pydev_ipython",
    "_pydevd_bundle",
    "_pydev_bundle",
    "_pydev_runfiles",
    "_pydevd_frame_eval",
    "_pydevd_sys_monitoring",
    "_pydevd_sys_monitoring_cython",
]


def library_roots():
    paths = sysconfig.get_paths()
    roots = {os.path.realpath(paths[k]) for k in ("stdlib", "platstdlib", "purelib", "platlib") if paths.get(k)}
    return tuple(sorted(roots))


def site_roots():
    paths = sysconfig.get_paths()
    return tuple(sorted({os.path.realpath(paths[k]) for k in ("purelib", "platlib") if paths.get(k)}))


_mach = None


def os_thread_count():
    """Threads the OS sees in this process, native ones included (Python's count misses them)."""
    global _mach
    try:
        return len(os.listdir("/proc/self/task"))  # Linux
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            if _mach is None:
                import ctypes

                libc = ctypes.CDLL(None)
                libc.task_threads.argtypes = [
                    ctypes.c_uint,
                    ctypes.POINTER(ctypes.POINTER(ctypes.c_uint)),
                    ctypes.POINTER(ctypes.c_uint),
                ]
                libc.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_size_t, ctypes.c_size_t]
                # the live variable: a forked process has its own task port
                _mach = (ctypes, libc, ctypes.c_uint.in_dll(libc, "mach_task_self_"))
            ctypes, libc, task_self = _mach
            task = task_self.value
            threads, count = ctypes.POINTER(ctypes.c_uint)(), ctypes.c_uint()
            if libc.task_threads(task, ctypes.byref(threads), ctypes.byref(count)) == 0:
                n = count.value
                for i in range(n):
                    libc.mach_port_deallocate(task, threads[i])
                size = n * ctypes.sizeof(ctypes.c_uint)
                libc.vm_deallocate(task, ctypes.cast(threads, ctypes.c_void_p).value, size)
                return n
        except (OSError, AttributeError, ValueError):
            pass
    return threading.active_count()


def thread_counts():
    return threading.active_count(), os_thread_count()


def more_threads(base, settle=0.1):
    """Whether a thread was started since ``thread_counts()`` returned ``base`` and is still alive.

    A Python thread that was just joined can stay in the OS count for a moment while it exits,
    so an OS-only excess gets ``settle`` seconds to go away; one that is really running won't.
    """
    py, native = base
    if threading.active_count() > py:
        return True
    deadline = time.monotonic() + settle
    while os_thread_count() > native:
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.005)
    return False


def under(path, roots):
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def module_file(module):
    try:
        f = module.__dict__.get("__file__")
    except Exception:  # noqa: BLE001 - odd module objects: treat as having no file
        return None
    return os.path.realpath(f) if isinstance(f, str) else None


def loaded_files():
    return sorted({f for m in list(sys.modules.values()) if (f := module_file(m))})


_OWN_DIR = os.path.dirname(os.path.realpath(__file__))


def blame(exc, roots):
    """The project file an import failure came from, or None if it came from libraries.

    A library that fails because project code is broken right now (a syntax error in
    ``settings.py``) is worth trying again once that file changes; one that fails on
    its own (it needs ``django.setup()``) is not. Only where each exception in the
    chain was raised counts: a library's ``AppRegistryNotReady`` passes through the
    project's ``models.py`` without being its fault.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        where, tb = None, exc.__traceback__
        while tb is not None:
            f = tb.tb_frame.f_code.co_filename
            if f and not f.startswith("<"):  # skip importlib's frozen frames
                where = f
            tb = tb.tb_next
        if isinstance(exc, SyntaxError) and exc.filename:
            where = exc.filename
        if where:
            path = os.path.realpath(where)
            if not under(path, roots) and not path.startswith(_OWN_DIR + os.sep):
                return path
        exc = exc.__cause__ or exc.__context__
    return None


def settings_blame(roots):
    """The project file that breaks the settings module now, or None if it imports.

    Libraries that read settings at import time don't always let the error through
    (pydantic turns it into a ValidationError with no chain), so ``blame`` alone misses it.
    Imports the settings module: only call this in a throwaway process.
    """
    name = os.environ.get("DJANGO_SETTINGS_MODULE")
    if not name:
        return None
    try:
        importlib.import_module(name)
    except BaseException as e:  # noqa: BLE001 - any failure means "settings are broken"
        if cause := blame(e, roots):
            return cause
        try:
            spec = importlib.util.find_spec(name)
        except BaseException:  # noqa: BLE001
            return None
        return os.path.realpath(spec.origin) if spec and spec.origin else None
    return None


def excluded(name, prefixes):
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def candidates(report_modules, roots, already, exclude):
    """Library modules the child imported that the zygote has not, in import order."""
    out = []
    for name, path in report_modules:
        if name in already or not path or name == "__main__" or name.startswith("dj_spry"):
            continue
        if excluded(name, exclude) or not under(path, roots):
            continue
        out.append(name)
    return out


def probe_all(names, roots, timeout=60.0):
    """``probe`` every name in one go, however many start threads.

    A probe stops at the first module that starts a thread (the process is no longer a
    faithful copy of the zygote), so the rest go to a fresh probe that first imports the
    modules already found clean, as the zygote will have. Each round settles at least one
    name, so learning ends in one step instead of one more bad module per reload.
    """
    total = {"ok": [], "failed": [], "threaded": [], "blamed": {}}
    left = list(names)
    while left:
        result = probe(left, roots, timeout, ready=total["ok"])
        for key in ("ok", "failed", "threaded"):
            total[key] += result[key]
        total["blamed"].update(result["blamed"])
        if not result["threaded"]:
            break
        done = {*result["ok"], *result["failed"], *result["threaded"]}
        left = [n for n in left if n not in done]
    return total


def probe(names, roots, timeout=60.0, ready=()):
    """Import ``names`` in a forked copy of this process; report which were clean.

    Returns ``{"ok": [...], "failed": [...], "threaded": [...], "blamed": {name: file}}``;
    ``blamed`` names the project file behind a failure (see ``blame``). Probing stops at
    the first module that starts a thread: everything imported after it is untested.
    ``ready`` are modules already found clean, imported first without being judged.
    """
    empty = {"ok": [], "failed": [], "threaded": [], "blamed": {}}
    if not names:
        return empty
    sys.stdout.flush()
    sys.stderr.flush()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the forked probe
        os.close(r)
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        result = {"ok": [], "failed": [], "threaded": [], "blamed": {}}
        try:
            for name in ready:
                importlib.import_module(name)
            base = thread_counts()
            for name in names:
                before = set(sys.modules)
                try:
                    importlib.import_module(name)
                except BaseException as e:  # noqa: BLE001 - any failure means "do not preload"
                    result["failed"].append(name)
                    if cause := blame(e, roots):
                        result["blamed"][name] = cause
                    # The zygote won't run this import, so it won't have the submodules
                    # it left behind either: without this, importing one of them here
                    # would look clean and fail there.
                    for leftover in set(sys.modules) - before:
                        del sys.modules[leftover]
                    continue
                if more_threads(base):
                    result["threaded"].append(name)
                    break
                result["ok"].append(name)
            unblamed = [n for n in result["failed"] if n not in result["blamed"]]
            if unblamed and (cause := settings_blame(roots)):
                result["blamed"].update(dict.fromkeys(unblamed, cause))
        finally:
            data = json.dumps(result).encode()
            while data:
                data = data[os.write(w, data) :]
            os._exit(0)
    os.close(w)
    chunks, deadline = [], time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([r], [], [], left)[0]:
                os.kill(pid, 9)
                return {**empty, "failed": list(names)}
            chunk = os.read(r, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(r)
        os.waitpid(pid, 0)
    try:
        return json.loads(b"".join(chunks))
    except ValueError:
        return {**empty, "failed": list(names)}


def environment():
    """Changes when the interpreter changes or a package is installed, upgraded or removed."""
    parts = [sys.version]
    for root in site_roots():
        try:
            parts.append(f"{root}:{os.stat(root).st_mtime_ns}")
        except OSError:
            parts.append(root)
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


class Cache:
    """What earlier runs learned for this project: modules worth preloading, and bad ones.

    Discarded when the environment changes: a module that failed may import now, and
    one that imported may be gone.
    """

    def __init__(self, project_dir):
        from dj_spry.speedups import cache_path

        self.path = cache_path(project_dir, ".json")
        self.env = environment()
        self.modules, self.bad = [], []
        try:
            with open(self.path) as f:
                data = json.load(f)
            if data.get("env") == self.env:
                self.modules, self.bad = list(data.get("modules", [])), list(data.get("bad", []))
        except (OSError, ValueError, AttributeError):
            pass

    def save(self, modules, bad):
        self.modules, self.bad = list(modules), sorted(set(bad))
        from dj_spry.speedups import write_json

        write_json(self.path, {"env": self.env, "modules": self.modules, "bad": self.bad})
