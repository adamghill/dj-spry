"""Work a server child can skip or reuse, kept in the per-project cache between reloads and runs.

Each keeps stock's results exactly; it only avoids recomputing them.

* ``UrlMemo``: Django's URL resolver turns every URL regex into reverse-lookup templates
  (``django.utils.regex_helper.normalize``) the first time anything reverses a URL, after
  every reload. The result depends only on the pattern text, and admin repeats the same
  patterns for each model. Results are memoized, and saved for the next server process.
"""

import hashlib
import json
import os
import sys
import threading


def cache_path(project_dir, name):
    """A file in the per-project cache directory (next to the preload cache)."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    key = hashlib.sha1(f"{os.path.realpath(project_dir)}|{sys.executable}".encode()).hexdigest()[:16]
    return os.path.join(base, "dj-dev", f"{key}{name}")


def _write_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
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
        _write_json(self.path, data)


url_memo = None


def install_url_memo(project_dir):
    """Route Django's URL normalization through a ``UrlMemo``. Call before the URLconf loads."""
    global url_memo
    import django
    from django.urls import resolvers
    from django.utils import regex_helper

    url_memo = UrlMemo(cache_path(project_dir, "-urls.json"), regex_helper.normalize, django.__version__)
    regex_helper.normalize = url_memo
    resolvers.normalize = url_memo  # resolvers imported the name
    return url_memo


def save_url_memo():
    if url_memo is not None:
        url_memo.save()
