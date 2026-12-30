"""The server child: forked from the zygote, runs Django's own ``runserver``.

It runs the project's real ``runserver`` command (``django.contrib.staticfiles``'s
override included) with ``--noreload``, so system checks, the migrations warning,
the banner and static file serving behave exactly as stock. The only change is
the server class: it adopts the inherited listening socket instead of binding, and
on SIGTERM (the next child is starting) it stops accepting and finishes the requests
in progress, where stock would drop them.
"""

import contextlib
import json
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path

from django.utils import autoreload

from dj_spry import speedups, state

DRAIN_SECONDS = 2.0  # how long a replaced child keeps finishing requests already under way


class _Stop(BaseException):
    """Raised by the SIGTERM handler to leave serve_forever() without accepting more."""


def server_name(host, state_dir):
    """``socket.getfqdn(host)``, as HTTPServer.server_bind computes it, cached for the session.

    It is a reverse DNS lookup: 10+ ms on macOS for 127.0.0.1, much longer on some
    networks. The zygote can't do it itself (the resolver may start native threads).
    """
    names = state.read_json(state_dir, state.SERVER_NAMES) or {}
    if host not in names:
        names[host] = socket.getfqdn(host)
        state.write_json(state_dir, state.SERVER_NAMES, names)
    return names[host]


class _TailTee:
    """Stands in for ``sys.stderr``: writes through, and keeps the last ``limit`` characters."""

    def __init__(self, stream, limit=64 * 1024):
        self._stream, self._limit, self._parts, self._size = stream, limit, [], 0

    def write(self, s):
        self._parts.append(s)
        self._size += len(s)
        if self._size > 2 * self._limit:
            kept = "".join(self._parts)[-self._limit :]
            self._parts, self._size = [kept], len(kept)
        return self._stream.write(s)

    def text(self):
        return "".join(self._parts)[-self._limit :]

    def __getattr__(self, name):  # flush, fileno, isatty, encoding...
        return getattr(self._stream, name)


def capture_stderr():
    """Keep what this child prints to stderr (tracebacks, system check errors), for the 503 page."""
    sys.stderr = _TailTee(sys.stderr)
    return sys.stderr


def tracking_handler(base):
    """The runserver request handler, telling the server when a request is in progress."""

    class Handler(base):
        def parse_request(self):
            self.server.busy(self.request, True)
            self.server.current.conn = self.request
            return super().parse_request()

        def handle_one_request(self):
            try:
                super().handle_one_request()
            finally:
                self.server.busy(self.request, False)
                # After the response: URL patterns are normalized by the first request that
                # reverses one.
                speedups.save_url_memo()
                report_new_modules()

    Handler.__name__ = base.__name__
    return Handler


def inherited_server_cls(base, fd, state_dir=None, tls_context=None):
    class InheritedSocketServer(base):
        def __init__(self, server_address, RequestHandlerClass, *args, **kwargs):
            # Connections with a request in progress: from accept() to the end of the first
            # request (it may be on its way), then while a later one is handled. Idle
            # keep-alive connections are not waited for.
            self._busy = set()
            self._idle = threading.Condition()
            self.current = threading.local()  # the connection each handler thread serves
            self._handling = self._stopping = False
            super().__init__(server_address, tracking_handler(RequestHandlerClass), *args, **kwargs)

        def server_bind(self):
            # TCPServer.__init__ made a fresh socket: swap in the zygote's, which is
            # already bound and listening, then do what HTTPServer/WSGIServer do.
            self.socket.close()
            self.socket = socket.socket(fileno=os.dup(fd))
            self.server_address = self.socket.getsockname()
            host, port = self.server_address[:2]
            self.server_name = server_name(host, state_dir) if state_dir else socket.getfqdn(host)
            self.server_port = port
            self.setup_environ()
            if tls_context is not None:
                self.base_environ["HTTPS"] = "on"  # wsgiref: makes wsgi.url_scheme "https"

        def server_activate(self):
            pass  # the zygote already called listen()

        def busy(self, conn, busy):
            with self._idle:
                if busy:
                    self._busy.add(conn)
                else:
                    self._busy.discard(conn)
                    self._idle.notify_all()

        def set_app(self, application):
            from django.http import FileResponse

            def app(environ, start_response):
                response = application(environ, start_response)
                # A stream that may never end (server-sent events, long polling) would
                # keep the old child, and the browser on it, for the whole drain.
                # Files end soon: those are waited for.
                if getattr(response, "streaming", False) and not isinstance(response, FileResponse):
                    self.busy(self.current.conn, False)
                return response

            super().set_app(app)

        # Django puts ThreadingMixIn first in the MRO: these two are the methods it leaves alone.
        def get_request(self):
            conn, addr = super().get_request()
            if tls_context is not None:
                from dj_spry import tls

                conn = tls.wrap(tls_context, conn)
            self.busy(conn, True)
            return conn, addr

        def handle_error(self, request, client_address):
            if tls_context is not None:
                from dj_spry import tls

                if tls.handled(sys.exc_info()[1], client_address[0]):
                    return
            super().handle_error(request, client_address)

        def shutdown_request(self, request):
            try:
                super().shutdown_request(request)
            finally:
                self.busy(request, False)

        def _on_sigterm(self, signum, frame):
            # Stop accepting (connections wait in the backlog for the next child), then
            # finish the requests in progress. Never interrupt an accept() under way: the
            # connection it took would be lost.
            signal.signal(
                signal.SIGTERM, signal.SIG_IGN
            )  # the zygote SIGKILLs a drain that overruns
            self._stopping = True
            if not self._handling:
                raise _Stop

        def _handle_request_noblock(self):
            self._handling = True
            try:
                super()._handle_request_noblock()
            finally:
                self._handling = False

        def service_actions(self):
            super().service_actions()
            if self._stopping:
                raise _Stop

        def serve_forever(self, poll_interval=0.5):
            signal.signal(signal.SIGTERM, self._on_sigterm)
            try:
                with contextlib.suppress(_Stop):
                    try:
                        super().serve_forever(poll_interval)
                    finally:
                        self._handling = True  # nothing left to stop: _on_sigterm must not raise
                if self._stopping:
                    with self._idle:
                        self._idle.wait_for(lambda: not self._busy, DRAIN_SECONDS)
                    raise SystemExit(0)
            finally:
                # Ctrl-C ends this process, and then the zygote sends SIGTERM: neither may
                # interrupt Python's exit (atexit callbacks). The zygote SIGKILLs one that hangs.
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGINT, signal.SIG_IGN)

    InheritedSocketServer.__name__ = base.__name__
    return InheritedSocketServer


class Reloader(autoreload.BaseReloader):
    """Stands in for stock's reloader as the sender of Django's autoreload signals.

    Receivers of ``autoreload_started`` register what to watch (``watch_dir``,
    ``extra_files``); the supervisor watches it. Changed files come back here and go to
    ``file_changed`` receivers, as stock does: Django's own reset template loaders and
    translations, django-browser-reload tells the browser. A file none handles needs
    a new server process, which the zygote is asked for.
    """

    def __init__(self, request_fd):
        super().__init__()
        self.request_fd = request_fd

    def notify_file_changed(self, path):
        results = autoreload.file_changed.send(sender=self, file_path=path)
        if not any(res[1] for res in results):
            os.write(self.request_fd, f"reload {os.getpid()} {path}\n".encode())
            return False
        return True

    def tick(self):  # pragma: no cover - the supervisor does the watching
        yield

    def watched(self):
        """What receivers asked to watch.

        As registered (receivers compare paths) and as real paths.
        """
        return {
            "globs": [
                [str(d), os.path.realpath(d), sorted(g)] for d, g in self.directory_globs.items()
            ],
            "files": [[str(f), os.path.realpath(f)] for f in self.extra_files],
        }


reloader = None  # set once the server is up


def listen(changes_fd):
    """Changed files from the zygote, one JSON list per line. EOF: the zygote is gone or done."""

    def run():
        try:
            with os.fdopen(changes_fd, "rb", buffering=0) as f:
                for line in iter(f.readline, b""):
                    if reloader is None:
                        continue
                    for path in json.loads(line):
                        if not reloader.notify_file_changed(Path(path)):
                            break  # a new process is on its way
        finally:
            os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=run, name="dj-spry-changes", daemon=True).start()


_reported = {
    "count": None,
    "again": None,
}  # len(sys.modules) when last reported; how to report again
_report_lock = threading.Lock()


def report_new_modules():
    """After a request: report again if it imported modules (an import inside a view), so the
    supervisor watches them too. Stock's reloader rescans ``sys.modules`` every second."""
    if _reported["again"] is None or len(sys.modules) == _reported["count"]:
        return
    with _report_lock:
        if len(sys.modules) != _reported["count"]:
            _reported["again"]()


def report(state_dir, started, inherited, migration_check_skipped=None):
    # Modules inherited from the zygote are left out: their files are already pinned,
    # and the zygote has them. That is most of them, and realpath() isn't free.
    _reported["count"] = len(sys.modules)
    modules = []
    for name, module in list(sys.modules.items()):
        if name in inherited:
            continue
        f = module.__dict__.get("__file__") if hasattr(module, "__dict__") else None
        modules.append([name, os.path.realpath(f) if isinstance(f, str) else None])
    state.write_json(
        state_dir,
        state.CHILD_REPORT,
        {
            "pid": os.getpid(),
            "modules": modules,
            "watch": reloader.watched() if reloader else {"globs": [], "files": []},
            "ready_ms": (time.time() - started) * 1000,
            "migration_check_skipped": migration_check_skipped,
        },
    )


def unsupported(cmd):
    """Stop with a clear message if the project's runserver doesn't use Django's server.

    dj-spry hands the server its listening socket by subclassing the server class, which only
    works for socketserver-based ones (Django's, and overrides that keep it). daphne's
    runserver (also channels') runs a Twisted server instead.
    """
    server_cls = getattr(cmd, "server_cls", None)
    if isinstance(server_cls, type) and issubclass(server_cls, socketserver.BaseServer):
        return
    module = type(cmd).__module__
    app = module.removesuffix(".management.commands.runserver")
    print(  # noqa: T201 - server output
        f"dj-spry: the runserver command from {app!r} uses its own server "
        f"({getattr(server_cls, '__module__', '?')}.{getattr(server_cls, '__qualname__', server_cls)}), "
        "which dj-spry doesn't support.\n"
        "Use `manage.py runserver` with this project.",
        file=sys.stderr,
        flush=True,
    )
    raise SystemExit(state.EXIT_UNSUPPORTED)


def prepare():
    """Everything a server does before it needs the changed code: the environment,
    ``django.setup()`` and finding the runserver command.

    A warm server runs this ahead of the change (see ``Zygote.spawn_warm``); a cold one runs
    it right before ``serve``. Returns what ``serve`` needs.
    """
    inherited = set(sys.modules)
    # Stock runs the server in the reloader's inner process, which has RUN_MAIN set;
    # projects use it to do things once (start a debugger, open a browser).
    os.environ["RUN_MAIN"] = "true"
    if os.environ.pop("DJ_SPRY_SET_OBJC_FORK_SAFETY", None):  # see Supervisor.start_zygote
        os.environ.pop("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", None)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    import django

    django.setup()

    from django.core.management import get_commands, load_command_class

    app = get_commands()["runserver"]
    cmd = app if not isinstance(app, str) else load_command_class(app, "runserver")
    return inherited, cmd


def connect_ahead():
    """Open the default database connection now, in a warm server, for the migrations check.

    A new process's first connect is often the slow part of that check (tens of ms to a
    Postgres in Docker); the check's query still runs when the server starts, against the
    database as it is then.
    """
    from django.db import DEFAULT_DB_ALIAS, connections

    conn = connections[DEFAULT_DB_ALIAS]
    try:
        conn.ensure_connection()
    except Exception:  # noqa: BLE001 - the check will connect (and report) as stock does
        conn.close()


def drop_dead_connections():
    """Close connections opened ahead that died meanwhile (laptop sleep, database restart)."""
    from django.db import connections

    for conn in connections.all(initialized_only=True):
        if conn.connection is not None and not conn.is_usable():
            conn.close()


def serve(
    prepared,
    sock_fd,
    runserver_args,
    state_dir,
    started,
    changes_fd=None,
    request_fd=None,
    saved=None,
    ahead_ms=None,
    tls_context=None,
):
    inherited, cmd = prepared
    drop_dead_connections()
    if changes_fd is not None:
        listen(changes_fd)
    speedups.install_url_memo(os.getcwd())
    unsupported(cmd)
    migrations = speedups.MigrationCheckCache(os.getcwd())
    migrations.install(cmd)
    cmd.server_cls = inherited_server_cls(cmd.server_cls, sock_fd, state_dir, tls_context)
    if tls_context is not None:
        cmd.protocol = "https"  # for the address runserver prints
    stock_on_bind = cmd.on_bind

    def on_bind(server_port):
        global reloader
        stock_on_bind(server_port)
        if request_fd is not None:
            # Stock sends this from its reloader once apps are ready and the URLconf is loaded.
            reloader = Reloader(request_fd)
            autoreload.autoreload_started.send(sender=reloader)
        report(state_dir, started, inherited, migration_check_skipped=migrations.skipped)
        _reported["again"] = lambda: report(state_dir, started, inherited, migrations.skipped)
        took = (time.time() - (saved or started)) * 1000
        since = "the save" if saved else "starting"
        ahead = f" (setup done ahead, {ahead_ms:.0f} ms)" if ahead_ms is not None else ""
        print(  # noqa: T201 - server output
            f"dj-spry: serving (pid {os.getpid()}), ready {took:.0f} ms after {since}{ahead}",
            file=sys.stderr,
            flush=True,
        )

    cmd.on_bind = on_bind
    cmd.run_from_argv([sys.argv[0], "runserver", *runserver_args, "--noreload"])


def main(
    sock_fd,
    runserver_args,
    state_dir,
    started,
    changes_fd=None,
    request_fd=None,
    saved=None,
    tls_context=None,
):
    serve(
        prepare(),
        sock_fd,
        runserver_args,
        state_dir,
        started,
        changes_fd,
        request_fd,
        saved,
        tls_context=tls_context,
    )
