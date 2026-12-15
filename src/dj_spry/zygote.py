"""The zygote: holds framework imports; forks server children.

The listening socket is the supervisor's (``--sock-fd``): bound once, it outlives
every zygote. While no child serves, the zygote answers requests with a 503.

It must stay single-threaded (``fork()`` copies only the calling thread) and must
never call ``django.setup()``: project models can only be imported after setup, and
project code is what changes between reloads.

Commands arrive one per line on ``--cmd-fd`` from the supervisor:

* ``fork [ts]`` stop the current child (if any) and fork a new one; the old one
                finishes its requests in progress meanwhile
* ``learn``     preload library modules the last child reported
* ``changed J`` pass changed files (a JSON list) to the child, which sends Django's
                ``file_changed`` signal for each; a file no receiver handles makes the
                child ask for a new one (``reload PID PATH`` on the request pipe)
* ``touched J`` project files whose content changed (a JSON list, or ``"*"`` for too many to
                list): a warm server that read one holds old code, whatever the timestamps say
* ``exit``      stop the child and exit

A *warm* server is forked ahead of the next reload, once the current server is up: it runs
``django.setup()`` and waits. On the next fork it becomes the server itself (it never forks
again, so threads its ``ready()`` methods start are fine), unless a project file it loaded
changed since it was forked: then it is killed and a cold server forked instead.
``DJ_SPRY_WARM=0`` turns this off.

Exit code 3 asks the supervisor for a fresh zygote: a cached module failed to import
or started a thread, and the next zygote probes everything before importing it.
Exit code 4 (``state.EXIT_UNSUPPORTED``) passes on a server child's: give up.
"""

import argparse
import atexit
import contextlib
import errno
import gc
import importlib
import json
import os
import re
import select
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback

from dj_spry import partial, preload, state

RESTART_ME = 3
WARM = os.environ.get("DJ_SPRY_WARM", "1") != "0"
PARTIAL = WARM and os.environ.get("DJ_SPRY_PARTIAL") == "1"  # experimental: see partial.py
DRAIN_TIMEOUT = 5  # seconds an old child may take to finish its requests (it stops itself sooner)


def log(msg):
    print(f"dj-spry: {msg}", file=sys.stderr, flush=True)


def parse_args(argv):
    p = argparse.ArgumentParser(prog="python -m dj_spry.zygote")
    p.add_argument("--project-dir", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--cmd-fd", type=int, required=True)
    p.add_argument("--sock-fd", type=int, required=True)
    p.add_argument("--argv0", default="manage.py")
    p.add_argument("--pythonpath")
    p.add_argument("--no-preload", action="store_true")
    p.add_argument("--exclude", action="append", default=[])
    p.add_argument("runserver_args", nargs=argparse.REMAINDER)
    ns = p.parse_args(argv)
    if ns.runserver_args[:1] == ["--"]:
        ns.runserver_args = ns.runserver_args[1:]
    return ns


def listen_address(runserver_args):
    """The (addr, port, ipv6) runserver will use, parsed the way runserver parses it."""
    from django.core.management.commands.runserver import Command, naiveip_re

    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("addrport", nargs="?")
    ap.add_argument("--ipv6", "-6", action="store_true", dest="use_ipv6")
    for opt in ("--settings", "--pythonpath", "--verbosity", "-v"):
        ap.add_argument(opt)
    ns, _ = ap.parse_known_args(runserver_args)
    addr, port, ipv6 = "", Command.default_port, ns.use_ipv6
    if ns.addrport:
        m = re.match(naiveip_re, ns.addrport)
        if m is None or not m.group(5).isdigit():
            raise SystemExit(f'Error: "{ns.addrport}" is not a valid port number or address:port pair.')
        addr, _ipv4, _ipv6, _fqdn, port = m.groups()
        if addr and _ipv6:
            addr, ipv6 = addr[1:-1], True
    if not addr:
        addr = Command.default_addr_ipv6 if ipv6 else Command.default_addr
    return addr, int(port), ipv6, ns.pythonpath


def bind(addr, port, ipv6):
    """Bind and listen like runserver would. The supervisor calls this and keeps the socket."""
    sock = socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((addr, port))
    except OSError as e:
        errors = {
            errno.EACCES: "You don't have permission to access that port.",
            errno.EADDRINUSE: "That port is already in use.",
            errno.EADDRNOTAVAIL: "That IP address can't be assigned to.",
        }
        raise SystemExit(f"Error: {errors.get(e.errno, e)}") from None
    sock.listen(128)  # requests made during a reload wait here for the new child
    return sock


class Warm:
    """A server process that ran ``django.setup()`` ahead of the change, waiting to serve."""

    def __init__(self, pid, forked_ns, go_w, changes_w, ready_r):
        self.pid, self.forked_ns = pid, forked_ns
        self.go_w, self.changes_w, self.ready_r = go_w, changes_w, ready_r
        self.buf = b""
        self.files = None  # project files it loaded, once ready; None while it sets up
        self.missing = []  # project files it looked for and didn't find
        self.ready_ms = None
        self.ok = False
        self.error = None
        self.threads = []  # who started the threads its ready() methods left running
        self.late = {}  # path -> name: project modules first imported after django.setup()
        self.importers = {}  # name -> project modules that import it
        self.urlconfs = []  # late modules defining urlpatterns
        self.touched = set()  # files the supervisor saw change since the fork; "*": too many to list

    def read_ready(self):
        """Read its report; True once it is complete (it closes the pipe after writing)."""
        try:
            data = os.read(self.ready_r, 65536)
        except BlockingIOError:
            return False
        if data:
            self.buf += data
            return False
        os.close(self.ready_r)
        self.ready_r = None
        try:
            report = json.loads(self.buf or b"{}")
        except ValueError:
            report = {}
        self.files = report.get("files") if report.get("ok") else []
        self.missing = report.get("missing", [])
        self.ok = bool(report.get("ok"))
        self.ready_ms = report.get("ms")
        self.error = report.get("error")
        self.threads = report.get("threads", [])
        self.late = report.get("late", {})
        self.importers = report.get("importers", {})
        self.urlconfs = report.get("urlconfs", [])
        return True

    def stale(self):
        """Project files it loaded that changed (or went away) since it was forked.

        Change events decide; the ctime check is a second guard. ctime alone misses a change
        in the same second as the fork on filesystems with 1-second timestamps (HFS+, some
        network and VM shares), or when the file's clock is behind this one (a VM's).
        """
        if "*" in self.touched:
            return ["(many files)"]
        out = []
        for f in self.files or ():
            try:
                if f in self.touched or os.stat(f).st_ctime_ns >= self.forked_ns:
                    out.append(f)
            except OSError:
                out.append(f)
        return out + [f for f in self.missing if f in self.touched or os.path.exists(f)]

    def fresh(self):
        """No project file it loaded changed since it was forked (it may hold the old one)."""
        return self.ok and not self.stale()

    def close(self):
        for fd in (self.go_w, self.changes_w, self.ready_r):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self.go_w = self.changes_w = self.ready_r = None


class Zygote:
    def __init__(self, ns, sock):
        self.ns = ns
        self.sock = sock
        self.state_dir = ns.state_dir
        self.roots = preload.library_roots()
        self.cache = preload.Cache(ns.project_dir)
        self.exclude = [*preload.NEVER_PRELOAD, *ns.exclude]
        # Failures blamed on project files ({module: file}): kept out of this zygote, tried
        # again by the next one the supervisor starts (it does when one of those files changes).
        session = state.read_json(self.state_dir, state.SESSION) or {}
        self.blamed = dict(session.get("blamed", {}))
        self.settings_threads = bool(session.get("settings_threads"))
        self.probe_all = bool(session.get("probe_all"))
        self.child = None
        self.warm = None  # Warm: the next server, set up ahead of the change
        self.warm_failed = None  # why the last one's setup failed
        self.warm_off = False  # two in a row failed the same way: none for this zygote
        self.last_fork = (None, None)  # (started, saved) of the last reload a warm server took
        self.draining = {}  # pid -> deadline: old children finishing their requests
        self.pending = {}  # socket -> deadline: connections accepted while no child serves
        self.last_exit = None
        self.learned_from = None
        self.preload_ms = 0.0
        # Lines to the serving child (changed files). Its read end reaches EOF when the
        # zygote closes this or dies, however it died: the child stops then.
        self.child_w = None
        # Children ask for their replacement here ("reload PID PATH").
        self.req_r, self.req_w = os.pipe()

    # -- preloading ------------------------------------------------------------

    def save_session(self):
        state.write_json(
            self.state_dir,
            state.SESSION,
            {"blamed": self.blamed, "probe_all": self.probe_all, "settings_threads": self.settings_threads},
        )

    def restart_without(self, name, why):
        """A cached module failed here: start a fresh zygote that probes everything.

        The probe works out whether the module is bad for good, or only while some
        project file is broken, and finds every other module affected in one go.
        Only a failure despite a clean probe marks the module bad straight away.
        """
        if why == "started a thread" or self.probe_all:
            self.cache.save(self.cache.modules, [*self.cache.bad, name])
        log(f"preloading {name} {why}; restarting the preloader")
        self.probe_all = True
        self.save_session()
        sys.exit(RESTART_ME)

    def import_clean(self, names, trusted=()):
        """Probe ``names`` in a fork, then import the clean ones here.

        ``trusted`` modules imported cleanly in an earlier run (the cache): they skip
        the probe. If one fails now, the zygote restarts and probes everything, so a
        failed import never stays behind in a process that forks children.
        """
        if not names and not trusted:
            return 0
        result = preload.probe_all(
            names, self.roots, block_settings=self.settings_threads, interrupted=self.command_waiting
        )
        if result["needs_settings"]:
            self.settings_threads = True
            # Until the settings change: they are pinned through ``blamed``, so a change
            # starts a fresh zygote that tries these again.
            cause = preload.settings_file()
            if cause:
                result["blamed"].update(dict.fromkeys(result["needs_settings"], cause))
            else:
                result["threaded"] += result["needs_settings"]
            log(
                settings_threads_message(
                    len(result["needs_settings"]), result["thread_starts"], cause, self.ns.project_dir
                )
            )
        result["ok"] = [*trusted, *result["ok"]]
        self.blamed.update(result["blamed"])
        bad = set(self.cache.bad) | set(result["threaded"])
        bad |= {n for n in result["failed"] if n not in result["blamed"]}
        if result["threaded"]:
            log(f"skip preloading {', '.join(result['threaded'])} (would start a new thread)")
        failing = {n: c for n, c in result["blamed"].items() if n not in result["needs_settings"]}
        if failing:
            name, cause = next(iter(failing.items()))
            log(f"not preloading {name} for now: it fails in {os.path.relpath(cause, self.ns.project_dir)}")
        if result["blamed"]:
            self.save_session()
        base = preload.thread_counts()
        for name in result["ok"]:
            try:
                importlib.import_module(name)
            except BaseException:  # noqa: BLE001 - restart rather than fork from a half import
                self.cache.bad = sorted(bad)
                self.restart_without(name, "failed")
            if preload.more_threads(base):
                self.cache.bad = sorted(bad)
                self.restart_without(name, "started a thread")
        modules = list(dict.fromkeys([*self.cache.modules, *result["ok"]]))
        self.cache.save(modules, bad)
        # Collect now rather than on the way to fork(), and keep what survives out of the
        # children's GC passes (fewer copied pages).
        gc.collect()
        gc.freeze()
        return len(result["ok"])

    def initial_preload(self):
        if self.ns.no_preload:
            return
        t = time.perf_counter()
        skip = [*self.exclude, *self.cache.bad, *self.blamed]
        cached = [n for n in self.cache.modules if not preload.excluded(n, skip)]
        names = [n for n in preload.BASE_MODULES if n not in cached and not preload.excluded(n, skip)]
        if self.probe_all:
            names, cached = [*cached, *names], []
        self.import_clean([n for n in names if n not in sys.modules], trusted=cached)
        if self.probe_all:
            self.probe_all = False
            self.save_session()
        self.preload_ms = (time.perf_counter() - t) * 1000

    def learn(self):
        if self.ns.no_preload:
            return
        rep = state.read_json(self.state_dir, state.CHILD_REPORT)
        if not rep or rep["pid"] == self.learned_from:
            return
        self.learned_from = rep["pid"]
        skip = [*self.exclude, *self.cache.bad, *self.blamed]
        names = preload.candidates(rep["modules"], self.roots, sys.modules, skip)
        if names:
            t = time.perf_counter()
            n = self.import_clean(names)
            self.publish()
            if n:
                log(
                    f"preloaded {n} more library modules for the next reload ({(time.perf_counter() - t) * 1000:.0f} ms)"
                )

    def publish(self):
        state.write_json(
            self.state_dir,
            state.ZYGOTE,
            {
                "pid": os.getpid(),
                "port": self.sock.getsockname()[1],
                "modules": len(sys.modules),
                "preload_ms": self.preload_ms,
                # A change to any of these needs a new zygote: files it loaded, and
                # project files whose errors kept a library out of it.
                "pinned": sorted({*preload.loaded_files(), *self.blamed.values()}),
            },
        )

    # -- children --------------------------------------------------------------

    def reap(self):
        """Collect exited children; True if the serving child was one of them."""
        for pid in [self.child, *self.draining]:
            if pid is None:
                continue
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                done, status = pid, 0
            if done != pid:
                continue
            if pid == self.child:
                self.child, self.last_exit = None, os.waitstatus_to_exitcode(status)
                return True
            del self.draining[pid]
        return False

    def stop_child(self):
        """Ask the serving child to stop; it finishes its requests while the next one starts."""
        if self.child is None:
            return
        os.close(self.child_w)
        self.child_w = None
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.child, signal.SIGTERM)
        self.draining[self.child] = time.monotonic() + DRAIN_TIMEOUT
        self.child = None

    def kill_stragglers(self):
        now = time.monotonic()
        for pid, deadline in list(self.draining.items()):
            if now >= deadline:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                self.draining[pid] = now + 1

    def stop_all(self):
        self.discard_warm()
        self.stop_child()
        while self.draining:
            self.reap()
            self.kill_stragglers()
            if self.draining:
                time.sleep(0.005)

    def fork_child(self, started, saved=None, cold=False):
        """``started``: when the change was noticed. ``saved``: when the file was saved, for the
        "ready N ms after the save" line."""
        if not cold and self.use_warm(started, saved):
            return
        self.discard_warm()
        self.stop_child()
        self.close_pending()  # idle connections the child would never hear from
        sys.stdout.flush()
        sys.stderr.flush()
        r, w = os.pipe()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(self.state_dir, state.CHILD_ERROR))
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the child
            for fd in (self.ns.cmd_fd, w, self.req_r):
                os.close(fd)
            self.server_process(
                lambda child: child.main(
                    self.sock.fileno(), self.ns.runserver_args, self.state_dir, started, r, self.req_w, saved=saved
                )
            )
        os.close(r)
        os.set_blocking(w, False)  # a stuck child must not stall the zygote
        self.child, self.child_w = pid, w
        state.write_json(self.state_dir, state.CHILD_PID, {"pid": pid, "started": started})

    def server_process(self, body):  # pragma: no cover - runs in a forked server
        """Run ``body(child_module)`` as a server process; never returns."""
        code, output = 1, None
        try:
            from dj_spry import child

            output = child.capture_stderr()
            body(child)
            code = 0
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            if not isinstance(e.code, int) and e.code is not None:
                print(e.code, file=sys.stderr)
        except KeyboardInterrupt:
            code = 0
        except BaseException:  # noqa: BLE001 - report anything the server child raises
            traceback.print_exc()
        finally:
            try:
                atexit._run_exitfuncs()
                sys.stdout.flush()
                sys.stderr.flush()
                if code and output is not None:  # for the 503 page
                    state.write_json(self.state_dir, state.CHILD_ERROR, {"output": output.text()})
            finally:
                os._exit(code)

    # -- the warm server -------------------------------------------------------

    def spawn_warm(self):
        """Fork the next server now, to run ``django.setup()`` before the change it will serve."""
        if not WARM or self.warm_off or self.warm is not None or self.child is None:
            return
        go_r, go_w = os.pipe()
        changes_r, changes_w = os.pipe()
        ready_r, ready_w = os.pipe()
        sys.stdout.flush()
        sys.stderr.flush()
        forked_ns = time.time_ns()
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the warm server
            # The zygote's ends, and the serving child's pipe: the child must see EOF when the
            # zygote dies, not wait on this process.
            for fd in (self.ns.cmd_fd, go_w, changes_w, ready_r, self.req_r, self.child_w):
                if fd is not None:
                    os.close(fd)
            for conn in self.pending:
                conn.close()
            self.server_process(lambda child: self.warm_server(child, go_r, changes_r, ready_w))
        for fd in (go_r, changes_r, ready_w):
            os.close(fd)
        os.set_blocking(ready_r, False)
        self.warm = Warm(pid, forked_ns, go_w, changes_w, ready_r)

    def warm_server(self, child, go_r, changes_r, ready_w):  # pragma: no cover - runs in the warm server
        t = time.perf_counter()
        inherited = set(sys.modules)
        # Held back until it serves, so the log reads as it would from a server started then.
        held = [tempfile.TemporaryFile(), tempfile.TemporaryFile()]  # noqa: SIM115 - closed when it serves
        real = [os.dup(1), os.dup(2)]
        os.dup2(held[0].fileno(), 1)
        os.dup2(held[1].fileno(), 2)
        opened, recording = set(), [True]

        def hook(event, args):  # files ready() methods read, not only imported modules
            # Only reads: what it writes (bytecode, a log) can't be stale.
            if recording[0] and event == "open" and isinstance(args[0], str) and not args[0].endswith(".pyc"):
                mode, flags = args[1], args[2]
                if (mode is None or not set(str(mode)) & set("wax+")) and not flags & (os.O_WRONLY | os.O_RDWR):
                    opened.add(args[0])

        sys.addaudithook(hook)
        error = None
        before = set(threading.enumerate())
        try:
            prepared, ok = child.prepare(), True
        except (Exception, SystemExit) as e:  # noqa: BLE001 - a cold server will hit it again and show it
            prepared, ok, error = None, False, f"{type(e).__name__}: {e}"
        after_setup = set(sys.modules)
        ahead = False
        if ok and PARTIAL:
            try:
                partial.import_ahead()
                ahead = True
            except Exception:  # noqa: BLE001 - broken now: the server will show it when it runs them
                ahead = False
        recording[0] = False
        if ok:  # after recording: a database file isn't project code
            child.connect_ahead()
        sys.stdout.flush()
        sys.stderr.flush()
        files = set(opened)
        for name, module in list(sys.modules.items()):
            if name not in inherited:
                f = getattr(module, "__file__", None)
                if isinstance(f, str):
                    files.add(f)
        inside = os.path.join(self.ns.project_dir, "")
        # Not library files, even in a .venv inside the project: installs start a fresh zygote.
        outside = tuple(os.path.join(p, "") for p in (os.path.join(self.ns.project_dir, ".dj_spry_cache"), *self.roots))
        project = {
            r for r in (os.path.realpath(f) for f in files) if r.startswith(inside) and not r.startswith(outside)
        }
        # Files it looked for and didn't find (package metadata probes, optional configs):
        # a change only if they appear.
        missing = sorted(f for f in project if not os.path.exists(f))
        setup_ms = (time.perf_counter() - t) * 1000
        threads = sorted({thread_owner(t) for t in threading.enumerate() if t not in before})
        late, importers, urlconfs = {}, {}, []
        if ahead:
            mods = partial.project_modules(self.ns.project_dir, outside)
            late = {f: n for n, f in mods.items() if n not in after_setup}
            importers = partial.importers(mods)
            urlconfs = partial.urlconfs(late.values())
        report = {
            "ok": ok,
            "files": sorted(project - set(missing)),
            "missing": missing,
            "ms": setup_ms,
            "error": error,
            "threads": threads,
            "late": late,
            "importers": importers,
            "urlconfs": urlconfs,
        }
        with os.fdopen(ready_w, "wb") as f:
            f.write(json.dumps(report).encode())
        line = b""
        with os.fdopen(go_r, "rb", buffering=0) as f:
            line = f.readline()
        if not line or not ok:  # the zygote is gone, or it won't use this one
            os._exit(0)
        sys.stdout.flush()
        sys.stderr.flush()
        for fd, h in zip((1, 2), held, strict=False):
            os.dup2(real[fd - 1], fd)
            os.close(real[fd - 1])
            h.seek(0)
            data = h.read()
            if data:
                os.write(fd, data)
            h.close()
        timing, _, names = line.decode().partition("\t")
        names = json.loads(names) if names.strip() else []
        if names:
            t = time.perf_counter()
            try:
                partial.reimport(names)
            except BaseException as e:  # noqa: BLE001 - anything: start a cold server instead
                print(f"dj-spry: re-importing the changed modules failed ({type(e).__name__}: {e})", file=sys.stderr)
                sys.stderr.flush()
                os._exit(state.EXIT_PARTIAL_FAILED)
            reimported = (len(names), (time.perf_counter() - t) * 1000)
        else:
            reimported = None
        times = [float(x) for x in timing.split()]
        child.serve(
            prepared,
            self.sock.fileno(),
            self.ns.runserver_args,
            self.state_dir,
            times[0],
            changes_r,
            self.req_w,
            saved=times[1] if len(times) > 1 else None,
            ahead_ms=setup_ms,
            reimported=reimported,
        )

    def use_warm(self, started, saved):
        """Hand the reload to the warm server; False when there is none ready and fresh."""
        w = self.warm
        if w is not None:
            forget_warm(self.state_dir)
        names = None
        if PARTIAL and not self.warm_off and w is not None and w.ok and w.files is not None:
            stale = w.stale()
            if stale:  # only modules imported after setup changed: import those again
                names = partial.closure(stale, w.late, w.importers, w.urlconfs)
        if not names and (not WARM or self.why_not_warm(w)):
            return False
        self.last_fork = (started, saved)
        self.warm = None
        self.stop_child()
        self.close_pending()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(self.state_dir, state.CHILD_ERROR))
        try:
            os.write(w.go_w, f"{started} {saved or ''}\t{json.dumps(names) if names else ''}\n".encode())
        except OSError:  # it died: start one cold
            w.close()
            self.draining[w.pid] = time.monotonic()
            return False
        os.close(w.go_w)
        w.go_w = None
        os.set_blocking(w.changes_w, False)
        self.child, self.child_w = w.pid, w.changes_w
        state.write_json(self.state_dir, state.CHILD_PID, {"pid": w.pid, "started": started})
        return True

    def why_not_warm(self, w):
        """Log why the reload can't use the warm server; None when it can."""
        if w is None and self.learned_from is None and self.warm_failed is None:
            return "first start"  # nothing to say: there never is one yet
        if self.warm_off:
            return "off"  # said once, when it was turned off
        if w is None:
            why = "none set up yet" if self.warm_failed is None else f"its setup failed ({self.warm_failed})"
        elif w.files is None:
            why = "it was still setting up"
        else:
            stale = w.stale()
            if not stale:
                return None
            shown = ", ".join(os.path.relpath(f, self.ns.project_dir) for f in stale[:3])
            more = f" and {len(stale) - 3} more" if len(stale) > 3 else ""
            why = f"{shown}{more} changed since it was set up"
        log(f"not using the server set up ahead: {why}")
        return why

    def tell_warm_threads(self, owners):
        """Once a session: threads ready() starts run in two processes while a server waits set up
        ahead. Harmless for most (error reporting, tracing exporters); not for a job scheduler."""
        told = os.path.join(self.state_dir, state.WARM_THREADS_TOLD)
        if not owners or os.path.exists(told):
            return
        open(told, "w").close()
        log(
            f"threads started in ready() ({', '.join(owners)}) also run in the next server, set up ahead "
            "while this one serves. If running twice matters (a job scheduler, a queue worker), "
            "set DJ_SPRY_WARM=0."
        )

    def discard_warm(self):
        w, self.warm = self.warm, None
        if w is None:
            return
        forget_warm(self.state_dir)
        with contextlib.suppress(ProcessLookupError):
            os.kill(w.pid, signal.SIGKILL)
        w.close()
        self.draining[w.pid] = time.monotonic() + 1  # reaped with the old children

    # -- while no child is serving ---------------------------------------------

    def accept_pending(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        conn.setblocking(False)
        self.pending[conn] = time.monotonic() + 5

    def unavailable(self, conn):
        """Answer a request that arrived while no child was serving with a 503 and the error."""
        del self.pending[conn]
        with conn:
            try:
                request = conn.recv(65536)
                peer = conn.getpeername()[0]
                error = state.read_json(self.state_dir, state.CHILD_ERROR) or {}
                conn.settimeout(1)
                conn.sendall(unavailable_response(request, peer, self.last_exit, error.get("output", "")))
            except OSError:
                pass

    def close_pending(self, expired_only=False):
        now = time.monotonic()
        for conn, deadline in list(self.pending.items()):
            if not expired_only or now >= deadline:
                del self.pending[conn]
                conn.close()

    # -- main loop -------------------------------------------------------------

    def command_waiting(self):
        """A command (a reload) is waiting: learning should stop and let it through."""
        return bool(select.select([self.ns.cmd_fd], [], [], 0)[0])

    def command(self, line):
        """Run one command; False when it is time to exit."""
        cmd, _, rest = line.decode().partition(" ")
        if cmd == "fork":
            times = [float(t) for t in rest.split()] or [time.time()]
            self.fork_child(times[0], saved=times[1] if len(times) > 1 else None)
        elif cmd == "learn":
            self.learn()
            self.spawn_warm()
        elif cmd == "changed" and self.child is not None:
            with contextlib.suppress(BlockingIOError, BrokenPipeError):
                os.write(self.child_w, f"{rest}\n".encode())
        elif cmd == "touched" and self.warm is not None:
            self.warm.touched.update(json.loads(rest))
        elif cmd == "exit":
            return False
        return True

    def child_requests(self):
        for line in os.read(self.req_r, 65536).decode().splitlines():
            cmd, pid, path = (line.split(" ", 2) + ["", ""])[:3]
            # Stock: a file no file_changed receiver handled restarts the server.
            if cmd == "reload" and pid == str(self.child):
                log(f"{os.path.relpath(path, self.ns.project_dir)} changed, reloading")
                self.fork_child(time.time())

    def run(self):
        if self.ns.pythonpath:
            sys.path.insert(0, self.ns.pythonpath)
        self.initial_preload()
        self.publish()
        log(f"preloader ready (pid {os.getpid()}): {len(sys.modules)} modules preloaded in {self.preload_ms:.0f} ms")
        fd, buf = self.ns.cmd_fd, b""
        try:
            while True:
                if self.reap():
                    if self.last_exit == state.EXIT_UNSUPPORTED:
                        raise SystemExit(state.EXIT_UNSUPPORTED)
                    if self.last_exit == state.EXIT_PARTIAL_FAILED:
                        self.fork_child(*self.last_fork, cold=True)
                        continue
                    log(f"server process exited (code {self.last_exit}); waiting for a change")
                self.kill_stragglers()
                self.close_pending(expired_only=True)
                watch = [fd, self.req_r, *self.pending] + ([self.sock] if self.child is None else [])
                if self.warm is not None and self.warm.ready_r is not None:
                    watch.append(self.warm.ready_r)
                ready = select.select(watch, [], [], 0.25)[0]
                w = self.warm
                if w is not None and w.ready_r in ready and w.read_ready():
                    failed = None if w.ok else (w.error or "it exited")
                    if failed is not None and failed == self.warm_failed:
                        # ready() binds a fixed port the serving server holds, say: it won't pass.
                        self.warm_off = True
                        log(f"not setting up servers ahead any more: setup failed twice ({failed})")
                    self.warm_failed = failed
                    if w.ok:
                        self.tell_warm_threads(w.threads)
                        state.write_json(
                            self.state_dir, state.WARM, {"pid": w.pid, "setup_ms": w.ready_ms, "files": w.files}
                        )
                    else:
                        self.discard_warm()
                if self.req_r in ready:
                    self.child_requests()
                # Commands first: a pending "fork" beats answering 503.
                if fd in ready:
                    data = os.read(fd, 4096)
                    if not data:  # the supervisor went away
                        return
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not self.command(line):
                            return
                for conn in ready:
                    if conn in self.pending:
                        self.unavailable(conn)
                if self.sock in ready and self.child is None:
                    self.accept_pending()
        finally:
            self.close_pending()
            self.stop_all()


def thread_owner(thread):
    """The top-level package that started ``thread``: its target's module, else its class's."""
    target = getattr(thread, "_target", None)
    module = getattr(target, "__module__", None) or type(thread).__module__ or thread.name
    return module.split(".")[0]


def forget_warm(state_dir):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(os.path.join(state_dir, state.WARM))


def settings_threads_message(n, starts, settings_path, project_dir):
    """Say what in the settings starts threads, and what to do about it."""
    modules = f"{n} library modules that read settings at import"
    lines = sorted({s["line"] for s in starts if s.get("line")})
    packages = sorted({s["package"] for s in starts if s.get("package")})
    if not starts:  # found earlier (this is a later pass), or a native thread
        return f"skip preloading {modules} (your settings start a thread)"
    where = "your settings"
    if settings_path and lines:
        where = f"{os.path.relpath(settings_path, project_dir)}:{', '.join(map(str, lines))}"
    owners = f" ({', '.join(packages)})" if packages else ""
    return (
        f"{where} start threads{owners}, so {modules} can't be preloaded: each reload imports "
        "them again. Start those in an AppConfig.ready() to let dj-spry preload them "
        '(README: "Preventing threads").'
    )


LOOPBACK = ("127.", "::1", "::ffff:127.")

RECOVER_SCRIPT = """<script>
// Reload once the server is back: poll without reloading, so a long traceback stays put.
setInterval(async () => {
  try {
    const r = await fetch(location.href, {method: "HEAD", cache: "no-store"});
    if (r.status !== 503) location.reload();
  } catch (e) {}
}, 1000);
</script>"""


def unavailable_response(request, peer, last_exit, output):
    """The 503 for a request made while no server child runs (it crashed: a syntax error, a failed
    check). What the child printed is shown only to the same machine: a server bound to 0.0.0.0
    must not hand tracebacks to the network. Browsers get a page that reloads on recovery."""
    local = peer.startswith(LOOPBACK)
    output = re.sub(r"\x1b\[[0-9;]*m", "", output).strip() if local else ""  # no terminal colors
    title = f"dj-spry: the Django server process exited (code {last_exit})"
    headline = output.splitlines()[-1] if output else ""  # the exception, after a long traceback
    hint = (
        "Fix the error and save; this page reloads when the server is back."
        if output
        else ("See the terminal for the error; save a file to reload.")
    )
    accept = b""
    for line in request.split(b"\r\n")[1:]:
        if line.lower().startswith(b"accept:"):
            accept = line.lower()
    if b"text/html" in accept:
        import html

        detail = f"<pre>{html.escape(output)}</pre>" if output else ""
        body = (
            f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
            "<style>body{font:14px/1.5 system-ui,sans-serif;margin:2em;color:#222}"
            "pre{background:#f6f6f6;padding:1em;overflow:auto;font:13px/1.45 ui-monospace,monospace}</style>"
            f"</head><body><h1 style='font-size:1.3em'>{html.escape(title)}</h1>"
            + (f"<p style='font-size:1.15em;color:#b00020'><b>{html.escape(headline)}</b></p>" if headline else "")
            + f"<p>{hint}</p>{detail}"
            f"{RECOVER_SCRIPT}</body></html>"
        )
        kind = b"text/html"
    else:
        body = f"{title}\n" + (f"{headline}\n" if headline else "") + f"{hint}\n" + (f"\n{output}\n" if output else "")
        kind = b"text/plain"
    data = body.encode()
    return (
        b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: %s; charset=utf-8\r\nCache-Control: no-store\r\n"
        b"Retry-After: 1\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (kind, len(data), data)
    )


def main(argv=None):
    ns = parse_args(sys.argv[1:] if argv is None else argv)
    os.chdir(ns.project_dir)
    if ns.project_dir not in sys.path:
        sys.path.insert(0, ns.project_dir)
    # What stock's server process sees: settings often test `"runserver" in sys.argv`,
    # and libraries the zygote preloads may read settings.
    sys.argv = [ns.argv0, "runserver", *ns.runserver_args]
    # Ctrl-C reaches the whole process group; the supervisor decides what happens.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    sock = socket.socket(fileno=ns.sock_fd)
    Zygote(ns, sock).run()


if __name__ == "__main__":
    main()
