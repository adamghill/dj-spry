"""Time from saving a file to the dev server serving the change.

    .venv/bin/python bench/reload.py [--rounds 10]

Runs the example project (admin, DRF, django-ninja) under stock runserver (StatReloader,
polls every second), stock runserver + django-watchfiles (OS file events), and dj-spry.
Each round edits a view and waits until the new text is served; for each server, also
one edit of settings.py. Unset PYTHONDONTWRITEBYTECODE for realistic import times.
"""

import argparse
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from harness import MODES, Server, copy_example, edit, wait_for


def timed_edit(server, path, old, new, url, expect):
    edit(path, old, new)
    t = time.perf_counter()
    wait_for(server.port, url, lambda s, b: b == expect, timeout=30)
    return (time.perf_counter() - t) * 1000


def bench(mode, rounds, tmp):
    project = copy_example(Path(tmp) / mode.replace("+", "-"))
    views, settings = project / "shop/views.py", project / "example_project/settings.py"
    with Server(project, mode) as server:
        time.sleep(3)  # let dj-spry learn its preloads; let stock settle
        out = []
        for i in range(rounds):
            out.append(
                timed_edit(
                    server,
                    views,
                    f'MESSAGE = "v{i + 1}"',
                    f'MESSAGE = "v{i + 2}"',
                    "/",
                    f"v{i + 2}",
                )
            )
            time.sleep(1.2)  # well apart, so each edit is its own reload
        s = timed_edit(
            server, settings, 'GREETING = "hello"', 'GREETING = "bonjour"', "/greeting/", "bonjour"
        )
    return out, s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--modes", nargs="*", default=list(MODES))
    ns = ap.parse_args()
    if os.environ.get("PYTHONDONTWRITEBYTECODE"):
        print("note: PYTHONDONTWRITEBYTECODE is set; the servers run without it")
    print(
        f"{'server':18s} {'view edit: median':>18s} {'min':>7s} {'max':>7s}   {'settings edit':>13s}"
    )
    with tempfile.TemporaryDirectory() as tmp:
        for mode in ns.modes:
            out, s = bench(mode, ns.rounds, tmp)
            print(
                f"{mode:18s} {statistics.median(out):15.0f} ms {min(out):5.0f} ms {max(out):5.0f} ms   {s:10.0f} ms",
                flush=True,
            )


if __name__ == "__main__":
    main()
