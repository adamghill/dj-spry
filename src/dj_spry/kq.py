"""Per-file change events from kqueue (macOS, BSD): a save noticed in ~0.2 ms.

watchfiles on macOS gets directory-level FSEvents and yields a batch once ``step`` ms pass
with no new event: ~21 ms from a write at step 5. kqueue reports a write to a file it has
open at once. It needs one descriptor per file, so it watches only the files that matter
most (the project modules the server imported, the files the zygote pinned, dotenv
files); watchfiles still covers everything else.

Prototype: see the draft PR description for what it doesn't handle yet.
"""

import errno
import os
import resource
import select
import threading

AVAILABLE = hasattr(select, "kqueue") and hasattr(os, "O_EVTONLY")

# A write is often a truncate followed by writes: report once the file has been quiet this
# long, or a reload could hash (and serve) a half-written file.
SETTLE = 0.003
# Descriptors kept free for everything else (sockets, pipes, the files Django opens).
RESERVED_FDS = 256
MAX_FILES = 4096

_FFLAGS = (
    select.KQ_NOTE_WRITE
    | select.KQ_NOTE_EXTEND
    | select.KQ_NOTE_ATTRIB
    | select.KQ_NOTE_DELETE
    | select.KQ_NOTE_RENAME
    | select.KQ_NOTE_REVOKE
    if AVAILABLE
    else 0
)
_GONE = (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE) if AVAILABLE else 0


def raise_fd_limit(want):
    """Raise the soft descriptor limit towards ``want`` (macOS shells often start at 256)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft >= want:
        return soft
    target = want if hard == resource.RLIM_INFINITY else min(want, hard)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError):
        return soft
    return target


class FileWatcher:
    """Watch a changing set of files; call ``report(paths)`` from a thread on changes.

    ``watch(paths)`` replaces the set (call it whenever the server or zygote reports). A
    file that an editor replaces (write to a temp file, rename over) is opened again by
    path, so watching survives atomic saves.
    """

    def __init__(self, report):
        self.report = report
        self.kq = select.kqueue()
        self.lock = threading.Lock()
        self.fds = {}  # path -> fd
        self.paths = {}  # fd -> path
        self.wanted = set()
        self.reopen = set()  # paths gone after an atomic save, until they exist again
        self.wake_r, self.wake_w = os.pipe()
        self.closed = False
        self.kq.control([select.kevent(self.wake_r, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0, 0)
        limit = raise_fd_limit(MAX_FILES + RESERVED_FDS)
        self.max_files = max(0, min(MAX_FILES, limit - RESERVED_FDS))
        self.thread = threading.Thread(target=self._run, name="dj-spry-kqueue", daemon=True)
        self.thread.start()

    def watch(self, paths):
        paths = set(sorted(paths)[: self.max_files])
        with self.lock:
            self.wanted = paths
            for p in list(self.fds):
                if p not in paths:
                    self._close(p)
            for p in paths - set(self.fds):
                self._open(p)
            self.reopen &= paths

    def _open(self, path):
        try:
            fd = os.open(path, os.O_EVTONLY)
        except OSError as e:
            if e.errno == errno.ENOENT:
                self.reopen.add(path)
            return False
        ev = select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR, _FFLAGS)
        self.kq.control([ev], 0, 0)
        self.fds[path], self.paths[fd] = fd, path
        self.reopen.discard(path)
        return True

    def _close(self, path):
        fd = self.fds.pop(path, None)
        if fd is not None:
            self.paths.pop(fd, None)
            os.close(fd)  # closing removes its kevent

    def _run(self):
        while not self.closed:
            # Paths gone after an atomic save come back within milliseconds: poll for them.
            timeout = 0.005 if self.reopen else None
            events = self.kq.control(None, 64, timeout)
            changed = set()
            while True:
                changed |= self._handle(events)
                if not changed:
                    break
                events = self.kq.control(None, 64, SETTLE)  # until the file is quiet
                if not events:
                    with self.lock:
                        back = self._reopened(changed)
                    if not back:
                        break
                    changed |= back
            if changed:
                self.report(changed)

    def _handle(self, events):
        changed = set()
        with self.lock:
            for ev in events:
                if ev.ident == self.wake_r:
                    os.read(self.wake_r, 4096)
                    continue
                path = self.paths.get(ev.ident)
                if path is None:
                    continue
                changed.add(path)
                if ev.fflags & _GONE:
                    self._close(path)
                    if path in self.wanted and not self._open(path):
                        self.reopen.add(path)
            changed |= self._reopened(set())
        return changed

    def _reopened(self, changed):
        """Paths an atomic save had removed that exist again: they changed. Lock held."""
        back = {p for p in list(self.reopen) if p in self.wanted and os.path.exists(p)}
        for p in back:
            self._open(p)
        return back - changed

    def close(self):
        """Stop the thread and close every descriptor."""
        self.closed = True
        os.write(self.wake_w, b"x")
        self.thread.join(timeout=1)
        with self.lock:
            for p in list(self.fds):
                self._close(p)
        self.kq.close()
        os.close(self.wake_r)
        os.close(self.wake_w)
