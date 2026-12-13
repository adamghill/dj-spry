import os
import queue
import time

import pytest

from dj_spry import kq

pytestmark = pytest.mark.skipif(not kq.AVAILABLE, reason="kqueue is macOS/BSD")


@pytest.fixture
def watched(tmp_path):
    f = tmp_path / "views.py"
    f.write_text("A = 1\n")
    path = os.path.realpath(f)
    reports = queue.Queue()
    w = kq.FileWatcher(reports.put)
    w.watch([path])
    yield path, reports
    w.close()


def next_report(reports):
    paths = reports.get(timeout=1)
    time.sleep(0.05)
    assert reports.empty(), "one save, one report"
    return paths


def test_a_write_in_place_is_reported_once_with_its_content(watched):
    path, reports = watched
    with open(path, "w") as f:
        f.write("A = 2\n")
    assert next_report(reports) == {path}


def test_an_atomic_save_is_reported_and_watching_goes_on(watched):
    # vim and PyCharm write a temp file and rename it over: the watched inode is gone.
    path, reports = watched
    for n in (3, 4):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"A = {n}\n")
        os.replace(tmp, path)
        assert next_report(reports) == {path}
    with open(path, "w") as f:  # the new inode is watched
        f.write("A = 5\n")
    assert next_report(reports) == {path}


def test_a_truncate_then_write_is_reported_after_the_write(watched):
    path, reports = watched
    with open(path, "w") as f:
        f.flush()
        os.fsync(f.fileno())
        time.sleep(0.001)
        f.write("A = 6\n")
    next_report(reports)
    with open(path) as f:
        assert f.read() == "A = 6\n"


def test_files_no_longer_wanted_are_closed(watched, tmp_path):
    path, reports = watched
    other = tmp_path / "other.py"
    other.write_text("")
    w = kq.FileWatcher(reports.put)
    w.watch([path, str(other)])
    assert len(w.fds) == 2
    w.watch([path])
    assert list(w.fds) == [path]
    w.close()
