"""The warm server's freshness check, and the change events that feed it (no processes involved)."""

import os
import time

from dj_spry.supervisor import Supervisor
from dj_spry.zygote import Warm


def warm_that_read(files, forked_ns):
    w = Warm(pid=0, forked_ns=forked_ns, go_w=None, changes_w=None, ready_r=None)
    w.files, w.ok = [str(f) for f in files], True
    return w


def test_a_change_event_makes_a_warm_server_stale_whatever_the_timestamps_say(tmp_path):
    # 1-second timestamps, or a file clock behind this one: the change looks older than the fork.
    read, other = tmp_path / "models.py", tmp_path / "views.py"
    read.write_text("a\n")
    other.write_text("a\n")
    w = warm_that_read([read], forked_ns=time.time_ns() + 3600 * 10**9)
    assert w.fresh()
    w.touched.add(str(other))  # a file it didn't read
    assert w.fresh()
    w.touched.add(str(read))
    assert not w.fresh() and w.stale() == [str(read)]


def test_too_many_changes_to_list_make_a_warm_server_stale(tmp_path):
    w = warm_that_read([], forked_ns=time.time_ns() + 3600 * 10**9)
    w.touched.add("*")
    assert not w.fresh()


def test_a_missing_file_that_was_touched_counts(tmp_path):
    w = warm_that_read([], forked_ns=time.time_ns())
    w.missing = [str(tmp_path / "optional.txt")]
    assert w.fresh()
    w.touched.add(str(tmp_path / "optional.txt"))  # created and deleted again before the reload
    assert not w.fresh()


def test_the_supervisor_reports_changed_project_files_before_forking(tmp_path):
    project, state_dir = tmp_path / "proj", tmp_path / "state"
    project.mkdir()
    state_dir.mkdir()
    views, outside = project / "views.py", tmp_path / "elsewhere.py"
    views.write_text("a\n")
    outside.write_text("a\n")
    sup = Supervisor(os.path.realpath(project), str(state_dir), [], sock=None)
    sent = []
    sup.send = sent.append
    sup.on_changes({os.path.realpath(views), os.path.realpath(outside)}, time.time())
    assert sent[0] == f'touched ["{os.path.realpath(views)}"]'
    assert sent[1].startswith("fork ")  # the server is down: any .py reloads


def test_the_next_server_is_set_up_before_learning_starts():
    # Learning can take seconds; a save meanwhile should find a warm server, not a cold fork.
    from dj_spry.zygote import Zygote

    z = object.__new__(Zygote)
    calls = []
    z.spawn_warm = lambda: calls.append("spawn_warm")
    z.learn = lambda: calls.append("learn")
    assert z.command(b"learn")
    assert calls == ["spawn_warm", "learn"]
