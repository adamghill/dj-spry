"""The supervisor: watches files and tells the zygote what each change needs.

* a file the zygote has loaded changed (a library, or ``settings.py`` when a
  library imported it early)  -> start a new zygote, then a new child
* a Python module the server child imported changed -> fork a new child
* a file Django's ``autoreload_started`` receivers watch changed (templates,
  translations, a library's own) -> the child sends ``file_changed`` for it, as
  stock does; it asks for a restart if no receiver handles it

The supervisor may use threads (watchfiles does); the zygote may not.
"""

import argparse
import contextlib
import fnmatch
import glob
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import PurePosixPath

from dj_spry import interpreter_flags, preload, state

WATCH_STEP_MS = 5
OBJC_ADDED = (
    "DJ_SPRY_SET_OBJC_FORK_SAFETY"  # dj-spry, not the user, set OBJC_DISABLE_INITIALIZE_FORK_SAFETY
)
TOUCHED_MAX = 500  # more changed files than this in one go (a git checkout): "*" instead of a list
PACKAGES_SETTLE_SECONDS = 1.0  # site-packages unchanged this long: the install is done
# Library files outside the project are stat-polled this often (stock polls every second), and
# never between a project change and the reload it starts: thousands of stats cost ~30 ms.
EXTERNAL_POLL_SECONDS = 1.0

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".dj_spry_cache",  # written while serving: never a change
    ".hypothesis",
}


def log(msg):
    print(f"dj-spry: {msg}", file=sys.stderr, flush=True)  # noqa: T201 - server output


def glob_match(rel, pattern):
    """Whether ``rel`` (a relative path) is one ``Path.glob(pattern)`` would yield."""
    if hasattr(PurePosixPath, "full_match"):  # Python 3.13+
        return PurePosixPath(rel).full_match(pattern)
    return segments_match(rel.split("/"), pattern.split("/"))


def segments_match(parts, pats):
    """``glob_match`` before Python 3.13.

    ``**`` is any number of segments, else fnmatch per segment.
    """
    if not pats:
        return not parts
    if pats[0] == "**":
        return any(segments_match(parts[i:], pats[1:]) for i in range(len(parts) + 1))
    return (
        bool(parts)
        and fnmatch.fnmatchcase(parts[0], pats[0])
        and segments_match(parts[1:], pats[1:])
    )


def watched_as(path, watch):
    """``path`` as the ``autoreload_started`` receiver that watches it registered it, else None."""
    for registered, real in watch.get("files", []):
        if path == real:
            return registered
    for registered, real, globs in watch.get("globs", []):
        if path.startswith(real + os.sep):
            rel = os.path.relpath(path, real).replace(os.sep, "/")
            if any(glob_match(rel, g) for g in globs):
                return os.path.join(registered, rel)
    return None


def is_env_file(path):
    """``.env`` and ``.env.*`` (dotenvx: ``.env.local``, ``.env.production``, ``.env.keys``)."""
    name = os.path.basename(path)
    return name == ".env" or name.startswith(".env.")


def under_any(path, roots):
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def editable_roots(project_dir, path=None):
    """Source folders of editable installs (``pip install -e``, ``uv pip install -e``) outside the
    project, from the ``direct_url.json`` they record (PEP 610). Watched like the project."""
    import importlib.metadata

    roots = set()
    for dist in importlib.metadata.distributions(**({"path": path} if path is not None else {})):
        try:
            info = json.loads(dist.read_text("direct_url.json") or "{}")
        except (ValueError, OSError):
            continue
        url = info.get("url", "") if isinstance(info, dict) else ""
        if not info.get("dir_info", {}).get("editable") or not url.startswith("file:"):
            continue
        root = os.path.realpath(urllib.request.url2pathname(urllib.parse.urlparse(url).path))
        # Not the project, part of it, or a folder holding it: the project is watched already.
        if (
            os.path.isdir(root)
            and not under_any(root, [project_dir])
            and not under_any(project_dir, [root])
        ):
            roots.add(root)
    return sorted(roots)


def drop_bytecode(path):
    """Delete the cached bytecode of a changed ``.py`` file, so the next import compiles it.

    A ``.pyc`` is trusted while the source's mtime, in whole seconds, and size match the ones it
    was compiled from: a same-size edit within the same second would run the old code (under
    stock too). Every optimization level's file goes.
    """
    try:
        cached = importlib.util.cache_from_source(path)
    except (NotImplementedError, ValueError):
        return
    head = os.path.join(os.path.dirname(cached), os.path.basename(cached).split(".", 1)[0])
    for f in glob.glob(f"{glob.escape(head)}.{sys.implementation.cache_tag}*.pyc"):
        with contextlib.suppress(OSError):
            os.unlink(f)


_UNSEEN = object()


def digest(path):
    """A file's content hash; None if it can't be read (gone, a directory)."""
    try:
        with open(path, "rb") as f:
            return hashlib.blake2b(f.read(), digest_size=16).digest()
    except OSError:
        return None


class ContentHashes:
    """Content hashes of watched files, so a save that changes nothing doesn't reload.

    Stock reloads on any mtime change. A file's hash is taken when the server that loaded it
    reports (only if it wasn't modified since that server was forked: it may hold the older
    content), or else at its first change, which therefore always counts. 16 bytes a file.

    Each hash keeps the file's ctime too: an event for a file whose ctime hasn't moved is no
    change at all (macOS FSEvents reports some for files nobody touched), and is dropped
    without a word. ctime moves on every write, chmod or xattr change and can't be set back.
    """

    def __init__(self):
        self.known = {}  # path -> (ctime_ns or None, digest or None)

    @staticmethod
    def _state(p):
        try:
            ctime = os.stat(p).st_ctime_ns  # before reading: a write after it moves it again
        except OSError:
            return None, None
        return ctime, digest(p)

    def untouched(self, paths):
        """The paths hashed before whose ctime hasn't moved since: not changes at all."""
        out = set()
        for p in paths:
            if p not in self.known:
                continue
            try:
                ctime = os.stat(p).st_ctime_ns
            except OSError:
                ctime = None
            if ctime == self.known[p][0]:
                out.add(p)
        return out

    def remember(self, paths, before):
        """Hash ``paths`` not modified since ``before`` (a time.time()) and not hashed yet.

        By ctime as well as mtime: an edit can set its mtime back (``touch -r``, a tool keeping
        timestamps), and hashing it here would make its own change look like no change."""
        limit = int(before * 1e9)
        for p in paths:
            if p in self.known:
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_mtime_ns >= limit or st.st_ctime_ns >= limit:
                continue
            self.known[p] = self._state(p)

    def changed(self, paths):
        """The paths whose content differs from the last hash (or was never hashed)."""
        out = set()
        for p in paths:
            ctime, new = self._state(p)
            if self.known.get(p, (None, _UNSEEN))[1] != new:
                out.add(p)
            self.known[p] = (ctime, new)
        return out


def state_identity(state_dir, name):
    """Changes whenever ``state.write_json`` rewrites the file (it replaces it: a new inode)."""
    try:
        st = os.stat(os.path.join(state_dir, name))
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def saved_at(paths, noticed):
    """When the newest of ``paths`` was saved, to time a reload from the save, as the developer
    feels it, not from when the watcher noticed it. ``noticed`` if that looks wrong (a copy
    that kept an old mtime, a clock skew)."""
    times = []
    for p in paths:
        with contextlib.suppress(OSError):
            times.append(os.stat(p).st_mtime)
    newest = max(times, default=noticed)
    return newest if noticed - 5 < newest <= noticed else noticed


def plan(paths, *, pinned, child_files, watch, child_ready, extra=()):
    """What to do about changed ``paths``: ``(action, detail)`` or ``(None, None)``.

    * "zygote" / "child", with the path that decided it: a file the zygote loaded, a dotenv
      file or a path given with ``--watch`` (``extra``; settings may read them, and the
      zygote may hold settings), or a module the child imported (any ``.py`` when the child
      is not up, as stock watches the files whose import failed).
    * "changed", with the paths as registered: files ``autoreload_started`` receivers
      watch (Django's templates and translations among them). The child sends
      ``file_changed`` for each, as stock does, and asks for a restart if no receiver
      handles one.
    * anything else is ignored, as stock ignores files it doesn't watch.
    """
    paths = sorted(paths)
    for p in paths:
        if p in pinned or is_env_file(p) or under_any(p, extra):
            return "zygote", p
    for p in paths:
        if p.endswith(".py") and (not child_ready or p in child_files):
            return "child", p
        if p.endswith(".mo") and not child_ready:
            return "child", p
    if child_ready:
        changed = [r for p in paths if (r := watched_as(p, watch))]
        if changed:
            return "changed", changed
    return None, None


class Watcher:
    """Yields sets of changed real paths, at least once a second.

    Project files come from watchfiles when installed (OS events), else from stat
    polling. Library files outside the project (site-packages) are stat-polled.
    """

    def __init__(
        self, project_dir, external_files, extra=(), state_dir=None, editable=(), loaded_at=None
    ):
        self.project_dir = project_dir
        # When the serving server was forked (time.time()), or None: a library file first polled
        # after that may have changed since that server loaded it.
        self.loaded_at = loaded_at or (lambda: None)
        self.editable = list(
            editable
        )  # editable installs' source folders: OS events, like the project
        # dj-spry's own files, written while serving, are never changes
        self.own = [os.path.realpath(state_dir)] if state_dir else []
        self.external_files = external_files  # callable -> iterable of paths
        # --watch paths outside the project: OS events if they exist now, else polled.
        outside = [p for p in extra if not under_any(p, [project_dir])]
        self.extra_watched = [p for p in outside if os.path.exists(p)]
        self.extra_polled = [p for p in outside if not os.path.exists(p)]
        self.mtimes = {}
        self.polled_at = None  # time.monotonic() of the last external poll
        try:
            import watchfiles
        except ImportError:
            watchfiles = None
        self.watchfiles = watchfiles
        self.kind = "watchfiles" if watchfiles else "stat polling"

    def _stat(self, paths, since=None):
        """The paths whose mtime moved since the last call. A path not seen before counts as
        changed if it was modified after ``since`` (a time.time()), else it is the baseline."""
        changed = set()
        limit = None if since is None else int(since * 1e9)
        for p in paths:
            try:
                m = os.stat(p).st_mtime_ns
            except OSError:
                m = None
            edited_since = limit is not None and m is not None and m >= limit
            old = self.mtimes.get(p, 0 if edited_since else m)
            self.mtimes[p] = m
            if old != m:
                changed.add(p)
        return changed

    def poll_due(self):
        return self.polled_at is None or time.monotonic() - self.polled_at >= EXTERNAL_POLL_SECONDS

    def poll(self):
        """Changed library files and missing ``--watch`` paths (see EXTERNAL_POLL_SECONDS)."""
        self.polled_at = time.monotonic()
        return self._stat(self.external_files(), self.loaded_at()) | self._stat(self.extra_polled)

    def _project_files(self):
        for root, dirs, files in os.walk(self.project_dir):
            dirs[:] = [
                d for d in dirs if d not in IGNORED_DIRS and os.path.join(root, d) not in self.own
            ]
            for f in files:
                yield os.path.realpath(os.path.join(root, f))

    def __iter__(self):
        if self.watchfiles:
            # A batch is yielded once ``step`` ms pass with no new event, so detection takes
            # about two steps: 50 (the default) measured ~100 ms on macOS, 20 ~43, 5 ~21, 1 ~14
            # (FSEvents' own latency). A save split across steps costs an extra fork, cheap here,
            # and its second half is usually skipped as unchanged.
            self._stat(self.extra_polled)
            for changes in self.watchfiles.watch(
                self.project_dir,
                *self.editable,
                *self.extra_watched,
                watch_filter=self.watchfiles.DefaultFilter(
                    ignore_dirs=sorted({*self.watchfiles.DefaultFilter.ignore_dirs, *IGNORED_DIRS}),
                    ignore_paths=self.own,
                ),
                step=WATCH_STEP_MS,
                rust_timeout=1000,
                yield_on_timeout=True,
                raise_interrupt=True,
            ):
                changed = {os.path.realpath(p) for _, p in changes}
                if changed:
                    yield changed  # handled before any polling
                if not changed or self.poll_due():
                    yield self.poll()
        else:

            def polled():
                return [*self._project_files(), *self._extra_files(), *self._editable_files()]

            self._stat(polled())
            while True:
                time.sleep(0.5)
                yield self._stat(polled()) | self._stat(self.external_files(), self.loaded_at())

    def restart_files(self, watch):
        """Dotenv files in the project and every file under ``watch``: the files that restart
        the zygote when they change, hashed at startup so a no-op save of one never does."""
        yield from (f for f in self._project_files() if is_env_file(f))
        for p in watch:
            if os.path.isdir(p):
                for root, dirs, files in os.walk(p):
                    dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
                    yield from (os.path.realpath(os.path.join(root, f)) for f in files)
            else:
                yield p

    def _editable_files(self):
        for p in self.editable:
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
                yield from (os.path.join(root, f) for f in files)

    def _extra_files(self):
        for p in [*self.extra_watched, *self.extra_polled]:
            if os.path.isdir(p):
                for root, _, files in os.walk(p):
                    yield from (os.path.join(root, f) for f in files)
            else:
                yield p


class Supervisor:
    def __init__(
        self,
        project_dir,
        state_dir,
        runserver_args,
        sock,
        *,
        argv0="manage.py",
        pythonpath=None,
        no_preload=False,
        exclude=(),
        watch=(),
        cert_file=None,
        key_file=None,
    ):
        self.project_dir = project_dir
        self.state_dir = state_dir
        self.runserver_args = runserver_args
        # Bound once, here: a zygote restart never closes it, so connections made
        # meanwhile wait in the backlog instead of being refused or reset.
        self.sock = sock
        self.argv0 = argv0
        self.pythonpath = pythonpath
        self.no_preload = no_preload
        self.exclude = list(exclude)
        self.cert_file, self.key_file = cert_file, key_file
        self.watch = [os.path.realpath(p) for p in watch]
        self.zygote = None
        self.cmd_w = None
        self.started_zygote_at = None
        self.learned = None
        self.site_roots = preload.site_roots()
        self.stdlib_roots = tuple(r for r in preload.library_roots() if r not in self.site_roots)
        self.editable = editable_roots(project_dir)
        self.hashes = ContentHashes()
        self.packages = preload.environment()
        self.packages_changed_at = None
        self._external = (None, [])  # (state files' identities, external_files() for them)

    # -- installed packages ------------------------------------------------------

    def check_packages(self, ts):
        """Start a fresh zygote once a pip install, upgrade or uninstall has settled.

        Stock picks those up on its next restart: it is a new interpreter. A zygote doesn't:
        it read ``.pth`` files (editable installs) when it started, and the libraries it
        preloaded already decided whether optional packages exist (DRF's ``compat`` tries
        ``import markdown``). Installs add or remove entries at the top of site-packages
        (``*.dist-info``, ``*.pth``), which changes the directory's mtime.
        """
        env = preload.environment()
        now = time.monotonic()
        if env != self.packages:
            self.packages, self.packages_changed_at = env, now  # wait for the install to finish
            return
        if (
            self.packages_changed_at is not None
            and now - self.packages_changed_at >= PACKAGES_SETTLE_SECONDS
        ):
            self.packages_changed_at = None
            log("installed packages changed, reloading (starting a new preloader)")
            self.restart_zygote(ts, fresh=True)

    # -- talking to the zygote -------------------------------------------------

    def start_zygote(self):
        r, w = os.pipe()
        args = [
            sys.executable,
            *interpreter_flags(),
            "-m",
            "dj_spry.zygote",
            "--project-dir",
            self.project_dir,
        ]
        args += [
            "--state-dir",
            self.state_dir,
            "--cmd-fd",
            str(r),
            "--sock-fd",
            str(self.sock.fileno()),
        ]
        args += ["--argv0", self.argv0]
        args += ["--no-preload"] if self.no_preload else []
        args += [f"--pythonpath={self.pythonpath}"] if self.pythonpath else []
        args += [f"--exclude={e}" for e in self.exclude]
        args += [f"--cert-file={self.cert_file}"] if self.cert_file else []
        args += [f"--key-file={self.key_file}"] if self.key_file else []
        fds = (r, self.sock.fileno())
        env = None
        if sys.platform == "darwin" and "OBJC_DISABLE_INITIALIZE_FORK_SAFETY" not in os.environ:
            # macOS aborts a forked child that initializes an Objective-C class (proxy lookup
            # does) if the parent ever had a second thread, even one long gone: importing
            # OpenTelemetry's SDK runs a short-lived thread pool. The zygote checks that no
            # thread is alive when it forks, which is what matters; the child takes the
            # variable out again, so its own subprocesses keep the default.
            env = {**os.environ, "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES", OBJC_ADDED: "1"}
        self.zygote = subprocess.Popen(  # noqa: S603 - this interpreter, dj-spry's own args
            [*args, "--", *self.runserver_args], pass_fds=fds, cwd=self.project_dir, env=env
        )
        os.close(r)
        self.cmd_w = w
        self.started_zygote_at = time.time()

    def send(self, line):
        assert self.cmd_w is not None  # restart_zygote() starts one right after stopping one
        with contextlib.suppress(OSError):  # housekeeping notices the dead zygote
            os.write(self.cmd_w, f"{line}\n".encode())

    def stop_zygote(self):
        if self.zygote is None:
            return
        if self.cmd_w is not None:  # None: Ctrl-C interrupted a restart's stop_zygote()
            self.send("exit")
            w, self.cmd_w = self.cmd_w, None
            os.close(w)
        try:
            self.zygote.wait(5)
        except subprocess.TimeoutExpired:
            self.zygote.kill()
            self.zygote.wait()
        self.zygote = None

    def restart_zygote(self, ts, fresh=False, saved=None):
        """``fresh``: a pinned file changed, so modules kept out because of it get another try."""
        self.stop_zygote()
        for name in (state.ZYGOTE, state.CHILD_PID, *([state.SESSION] if fresh else [])):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.state_dir, name))
        self.start_zygote()
        self.send(f"fork {ts} {saved}" if saved else f"fork {ts}")

    # -- state -----------------------------------------------------------------

    def external_files(self):
        """Files the zygote or the child loaded outside the project, as stock watches every loaded
        module: stat-polled. site-packages, ``PYTHONPATH``, ``.pth`` folders; not the standard
        library, nor editable installs (watched with OS events).

        Recomputed only when the zygote or the child rewrote its state file (each write
        replaces the file, so a new inode): it runs every second, and big projects load
        thousands of library files."""
        key = tuple(state_identity(self.state_dir, n) for n in (state.ZYGOTE, state.CHILD_REPORT))
        if key != self._external[0]:
            self._external = (key, self._external_files())
        return self._external[1]

    def _external_files(self):
        files = set((state.read_json(self.state_dir, state.ZYGOTE) or {}).get("pinned", []))
        rep = state.read_json(self.state_dir, state.CHILD_REPORT) or {}
        files.update(f for _, f in rep.get("modules", []) if f)
        outside = [
            f
            for f in files
            if not f.startswith(self.project_dir + os.sep)
            and (preload.under(f, self.site_roots) or not preload.under(f, self.stdlib_roots))
            and not preload.under(f, self.editable)
        ]
        # files autoreload_started receivers watch, wherever they are
        watched = (real for _, real in rep.get("watch", {}).get("files", []))
        return [*outside, *(f for f in watched if not f.startswith(self.project_dir + os.sep))]

    def housekeeping(self):
        assert self.zygote is not None and self.cmd_w is not None  # run() starts it first
        code = self.zygote.poll()
        if code is not None:
            if code == 3:
                log("restarting the preloader")
            elif code == state.EXIT_UNSUPPORTED:
                raise SystemExit(1)  # the child said why
            elif state.read_json(self.state_dir, state.ZYGOTE) is None:
                raise SystemExit(code)  # it never got going
            else:
                log(f"preloader exited unexpectedly (code {code}); restarting it")
            self.zygote = None
            os.close(self.cmd_w)
            self.restart_zygote(time.time())
            return
        rep = state.read_json(self.state_dir, state.CHILD_REPORT)
        if rep and rep["pid"] != self.learned:
            self.learned = rep["pid"]
            self.send("learn")
            self.remember_contents(rep)

    def remember_contents(self, rep):
        """Hash the project files the new server and the preloader loaded (see ContentHashes)."""
        forked = (state.read_json(self.state_dir, state.CHILD_PID) or {}).get("started")
        if forked is None:
            return
        pinned = (state.read_json(self.state_dir, state.ZYGOTE) or {}).get("pinned", [])
        files = {f for _, f in rep.get("modules", []) if f} | set(pinned)
        inside = self.project_dir + os.sep
        self.hashes.remember(sorted(f for f in files if f.startswith(inside)), forked)

    def on_changes(self, paths, ts):
        z = state.read_json(self.state_dir, state.ZYGOTE) or {}
        rep = state.read_json(self.state_dir, state.CHILD_REPORT) or {}
        current = (state.read_json(self.state_dir, state.CHILD_PID) or {}).get("pid")
        ready = bool(current) and rep.get("pid") == current

        def decide(paths):
            return plan(
                paths,
                pinned=set(z.get("pinned", [])),
                child_files={f for _, f in rep.get("modules", []) if f},
                watch=rep.get("watch", {}),
                child_ready=ready,
                extra=self.watch,
            )

        paths = set(paths) - self.hashes.untouched(paths)  # events for files nobody changed
        if not paths:
            return
        # Only files that could reload something are hashed: a SQLite database, a log or an
        # upload written on every request is never read. The rest count as changed.
        relevant = {p for p in paths if decide([p])[0] is not None}
        changed = self.hashes.changed(relevant)
        touched = (changed if ready else relevant) | (paths - relevant)
        inside = sorted(p for p in touched if p.startswith(self.project_dir + os.sep))
        if inside:  # before any fork: the warm server may have read one (see Warm.stale)
            self.send(f"touched {json.dumps(inside if len(inside) <= TOUCHED_MAX else ['*'])}")
        if ready and not changed:
            # Saved with nothing changed. While the server is down, any save retries, as in stock.
            action, path = decide(relevant)
            if action is not None:
                shown = os.path.relpath(
                    path if isinstance(path, str) else path[0], self.project_dir
                )
                log(f"{shown} saved unchanged; not reloading")
            return
        paths = changed if ready else relevant
        for p in paths:
            if p.endswith(".py"):
                drop_bytecode(p)
        action, path = decide(paths)
        if action == "changed":
            self.send(f"changed {json.dumps(path)}")  # the child logs if it needs replacing
            return
        if action is None:
            return
        shown = os.path.relpath(path, self.project_dir)
        if action == "zygote":
            why = "it is preloaded" if path in z.get("pinned", []) else "settings may read it"
            log(f"{shown} changed, reloading ({why}: starting a new preloader)")
            self.restart_zygote(ts, fresh=True, saved=saved_at(paths, ts))
        elif action == "child":
            log(f"{shown} changed, reloading")
            self.send(f"fork {ts} {saved_at(paths, ts)}")

    def run(self):
        watcher = Watcher(
            self.project_dir,
            self.external_files,
            self.watch,
            state_dir=self.state_dir,
            editable=self.editable,
            loaded_at=lambda: (state.read_json(self.state_dir, state.CHILD_PID) or {}).get(
                "started"
            ),
        )
        log(f"watching {self.project_dir} with {watcher.kind}")
        if self.editable:
            log("also watching editable installs: " + ", ".join(self.editable))
        if self.watch:
            log(
                "also watching "
                + ", ".join(os.path.relpath(w, self.project_dir) for w in self.watch)
            )
        started = time.time()
        self.start_zygote()
        self.send(f"fork {started}")  # timed from here: "ready N ms after starting"
        # While the zygote boots. Only files not modified since it started: it read those.
        self.hashes.remember(list(watcher.restart_files(self.watch)), started)
        for changed in watcher:
            ts = time.time()
            self.housekeeping()
            self.check_packages(ts)
            if changed:
                self.on_changes(changed, ts)


def certificate(cert_file, key_file):
    """Absolute paths (the zygote runs in the project's directory), once they are known to work."""
    if not cert_file:
        if key_file:
            raise SystemExit("dj-spry: --key-file needs --cert-file")
        return None, None
    from dj_spry import tls

    cert_file = os.path.abspath(cert_file)
    key_file = os.path.abspath(key_file) if key_file else None
    for path in filter(None, (cert_file, key_file)):
        if not os.path.isfile(path):
            raise SystemExit(f"dj-spry: {path} doesn't exist")
    try:
        tls.server_context(cert_file, key_file)
    except (OSError, ValueError) as e:  # ssl.SSLError is an OSError
        raise SystemExit(f"dj-spry: can't use the certificate {cert_file}: {e}") from None
    return cert_file, key_file


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="python -m dj_spry",
        description="Django dev server that forks each reload from a process with the framework already imported.",
    )
    p.add_argument(
        "--project-dir", default=os.getcwd(), help="directory containing manage.py (default: cwd)"
    )
    p.add_argument("--state-dir", help="where processes exchange state (default: a temp dir)")
    p.add_argument("--no-preload", action="store_true", help="fork from a bare interpreter")
    p.add_argument(
        "--exclude", action="append", default=[], help="module (and submodules) never to preload"
    )
    p.add_argument(
        "--watch",
        action="append",
        default=[],
        metavar="PATH",
        help="file or directory whose changes restart the server and zygote (.env and .env.* always do)",
    )
    p.add_argument("--cert-file", metavar="PATH", help="serve HTTPS with this certificate (PEM)")
    p.add_argument(
        "--key-file", metavar="PATH", help="its private key, if it isn't in the certificate's file"
    )
    p.add_argument("--argv0", default="manage.py", help=argparse.SUPPRESS)
    p.add_argument(
        "runserver_args", nargs=argparse.REMAINDER, help="arguments for runserver, after --"
    )
    ns = p.parse_args(sys.argv[1:] if argv is None else argv)
    args = ns.runserver_args[1:] if ns.runserver_args[:1] == ["--"] else ns.runserver_args
    project_dir = os.path.realpath(ns.project_dir)
    if not os.environ.get("DJANGO_SETTINGS_MODULE"):
        raise SystemExit("dj-spry: set DJANGO_SETTINGS_MODULE (or run `manage.py dev`)")
    if not hasattr(os, "fork"):
        log("os.fork() is not available here; running the stock runserver")
        code = "from django.core.management import execute_from_command_line as e; import sys; e(sys.argv)"
        raise SystemExit(
            subprocess.call(  # noqa: S603 - this interpreter
                [sys.executable, "-c", code, "runserver", *args], cwd=project_dir
            )
        )
    from dj_spry.zygote import bind, listen_address

    cert_file, key_file = certificate(ns.cert_file, ns.key_file)
    addr, port, ipv6, pythonpath = listen_address(args)
    sock = bind(addr, port, ipv6)
    state_dir = ns.state_dir or tempfile.mkdtemp(prefix="dj-spry-")
    os.makedirs(state_dir, exist_ok=True)
    stopping = False

    def interrupt(signum, frame):
        if not stopping:
            raise KeyboardInterrupt

    # Both clean up the zygote and child. A shell's `&` starts jobs with SIGINT ignored: keep that.
    signal.signal(signal.SIGTERM, interrupt)
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        signal.signal(signal.SIGINT, interrupt)
    sup = Supervisor(
        project_dir,
        state_dir,
        args,
        sock,
        argv0=ns.argv0,
        pythonpath=pythonpath,
        no_preload=ns.no_preload,
        exclude=ns.exclude,
        watch=ns.watch,
        cert_file=cert_file,
        key_file=key_file,
    )
    try:
        sup.run()
    except KeyboardInterrupt:
        stopping = True  # here too: leaving this block runs destructors, which can be interrupted
    finally:
        # One Ctrl-C can arrive twice (`uv run` and `just` forward it to a process group that
        # already got it). The flag comes first: signal.signal() is a call, so a signal could
        # still raise before it. SIG_IGN is for after main(): Python's exit puts the default
        # action back in place of a handler, and a late signal would kill the process.
        stopping = True
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sup.stop_zygote()
        sock.close()
        if not ns.state_dir:
            shutil.rmtree(state_dir, ignore_errors=True)
