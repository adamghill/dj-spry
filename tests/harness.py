"""Start a dev server (dj-spry or stock runserver) on a copy of the example project."""

import contextlib
import http.client
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

from dj_spry import state

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "example"
MODES = ("dj-spry", "stock", "stock+watchfiles")


def copy_example(dst):
    # .dj_spry_cache: left there by running the example by hand, and tests start without one.
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("__pycache__", ".dj_spry_cache"))
    return Path(dst)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(port, path="/", timeout=10, cafile=None):
    if cafile:
        context = ssl.create_default_context(cafile=cafile)
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout, context=context)
    else:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read().decode()
    finally:
        conn.close()


def wait_for(port, path, pred, timeout=20, cafile=None):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = get(port, path, max(0.1, deadline - time.monotonic()), cafile)
            if pred(*last):
                return last
        except OSError as e:
            last = e
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting on {path}; last response: {last!r}")


def edit(path, old, new):
    path = Path(path)
    text = path.read_text()
    assert old in text, (old, path)
    path.write_text(text.replace(old, new))


class Server:
    def __init__(
        self,
        project,
        mode="dj-spry",
        extra=(),
        python_flags=(),
        unbuffered_env=True,
        cafile=None,  # the certificate, for a server that uses HTTPS
    ):
        assert mode in (*MODES, "manage.py dev")
        self.project, self.mode = Path(project), mode
        self.state_dir = self.project / ".dj-spry-state"
        self.log_path = self.project / f"server-{mode}.log"
        self.port = free_port()
        self.cache_dir = str(self.project / ".dj_spry_cache")
        self.extra = list(extra)
        self.python_flags = list(python_flags)
        self.unbuffered_env = unbuffered_env
        self.cafile = cafile

    def get(self, path="/", timeout=10):
        return get(self.port, path, timeout, self.cafile)

    def wait_for(self, path, pred, timeout=20):
        return wait_for(self.port, path, pred, timeout, self.cafile)

    def start(self):
        env = dict(os.environ)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env["DJANGO_SETTINGS_MODULE"] = "example_project.settings"
        env["XDG_CACHE_HOME"] = str(self.project / ".cache-home")  # the fallback: never ~/.cache
        if self.unbuffered_env:
            env["PYTHONUNBUFFERED"] = "1"
        else:
            env.pop("PYTHONUNBUFFERED", None)
        addr = f"127.0.0.1:{self.port}"
        if self.mode == "manage.py dev":
            cmd = [sys.executable, *self.python_flags, "manage.py", "dev", addr]
        elif self.mode == "dj-spry":
            cmd = [sys.executable, "-m", "dj_spry", "--project-dir", str(self.project)]
            cmd += ["--state-dir", str(self.state_dir), *self.extra, "--", addr]
        else:
            if self.mode == "stock+watchfiles":
                env["EXAMPLE_WATCHFILES"] = "1"
            cmd = [sys.executable, *self.python_flags, "manage.py", "runserver", addr]
        self.log = open(self.log_path, "w")  # noqa: SIM115 - open for the server's lifetime
        self.proc = subprocess.Popen(
            cmd,
            cwd=self.project,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"server exited with {self.proc.returncode}:\n{self.output()}")
            try:
                if self.get("/", timeout=1)[0] == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.01)
        raise AssertionError(f"server never answered:\n{self.output()}")

    def zygote(self):
        return state.read_json(str(self.state_dir), state.ZYGOTE) or {}

    def output(self):
        self.log.flush()
        return self.log_path.read_text()

    def stop(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
            except ProcessLookupError:
                pass
        # the server child (stock) or zygote may outlive the leader briefly
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, signal.SIGKILL)
        self.log.close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
