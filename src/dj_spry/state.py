"""Small files shared between the supervisor, the zygote and the server child.

Everything is written atomically (write to a temp file, then ``os.replace``) so a
reader never sees half a file.
"""

import json
import os
import tempfile

ZYGOTE = "zygote.json"  # written by the zygote: pid, port, pinned module files
CHILD_PID = "child.pid"  # written by the zygote when it forks a server child
CHILD_REPORT = "child.json"  # written by the child once it is serving
SESSION = "session.json"  # written by the zygote: what a zygote restarted with exit code 3 must know
CHILD_ERROR = "child-error.json"  # written by a child that exits with an error: what it printed
WARM = "warm.json"  # written by the zygote while a warm server is ready: its pid and setup time
WARM_THREADS_TOLD = "warm-threads-told"  # created once the threads a warm server's ready() started were logged
SERVER_NAMES = "server-names.json"  # written by the child: socket.getfqdn() results, slow on some hosts

# Exit code of a server child, then the zygote, then the supervisor: the project's runserver
# can't run under dj-spry (no edit fixes that), so stop instead of waiting for a change.
EXIT_UNSUPPORTED = 4
# Exit code of a warm server whose partial re-import raised: fork a cold server at once.
EXIT_PARTIAL_FAILED = 5


def write_json(state_dir, name, data):
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=f".{name}.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, os.path.join(state_dir, name))


def read_json(state_dir, name):
    try:
        with open(os.path.join(state_dir, name)) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def mtime(state_dir, name):
    try:
        return os.stat(os.path.join(state_dir, name)).st_mtime_ns
    except FileNotFoundError:
        return None
