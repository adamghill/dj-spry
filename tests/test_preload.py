"""Which modules the zygote may preload, and what a failure is blamed on (no servers involved)."""

import importlib
import json
import os
import sys

import pytest

from dj_spry import preload


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    lib, proj = tmp_path / "lib", tmp_path / "proj"
    lib.mkdir()
    proj.mkdir()
    monkeypatch.syspath_prepend(str(lib))
    monkeypatch.syspath_prepend(str(proj))
    before = set(sys.modules)
    yield lib, proj, (os.path.realpath(lib), *preload.library_roots())
    for name in set(sys.modules) - before:
        del sys.modules[name]


def failure(name):
    try:
        importlib.import_module(name)
    except BaseException as e:  # noqa: BLE001
        return e
    raise AssertionError(f"{name} imported")


def test_a_failure_raised_in_project_code_is_blamed_on_that_file(dirs):
    lib, proj, roots = dirs
    (proj / "broken_settings.py").write_text("X = (\n")
    (proj / "undefined_settings.py").write_text("X = undefined\n")
    (lib / "reads_settings.py").write_text("import undefined_settings\n")
    assert preload.blame(failure("broken_settings"), roots) == os.path.realpath(proj / "broken_settings.py")
    assert preload.blame(failure("reads_settings"), roots) == os.path.realpath(proj / "undefined_settings.py")


def test_a_failure_raised_in_a_library_is_not_blamed_on_the_project(dirs):
    lib, proj, roots = dirs
    # like AppRegistryNotReady: raised by the library, on the way through project code
    (lib / "needs_setup.py").write_text("raise RuntimeError('apps are not ready')\n")
    (proj / "models_like.py").write_text("import needs_setup\n")
    (lib / "uses_models.py").write_text("import models_like\n")
    assert preload.blame(failure("uses_models"), roots) is None
    assert preload.blame(failure("not_installed_anywhere"), roots) is None


def test_probe_blames_broken_settings_even_when_a_library_hides_the_error(dirs, monkeypatch):
    lib, proj, roots = dirs
    (proj / "my_settings.py").write_text("X = (\n")
    # like pydantic: the settings error is caught, and a new one raised with no chain
    (lib / "hides_it.py").write_text(
        "ok = True\ntry:\n    import my_settings\nexcept Exception:\n    ok = False\n"
        "if not ok:\n    raise ValueError('bad config')\n"
    )
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "my_settings")
    result = preload.probe(["hides_it"], roots)
    assert result["failed"] == ["hides_it"]
    assert result["blamed"] == {"hides_it": os.path.realpath(proj / "my_settings.py")}


def test_probe_does_not_pass_submodules_a_failed_import_left_behind(dirs):
    lib, _proj, roots = dirs
    (lib / "pkg").mkdir()
    (lib / "pkg" / "__init__.py").write_text("from . import sub\nraise RuntimeError\n")
    (lib / "pkg" / "sub.py").write_text("")
    # in the zygote, pkg.sub would import pkg first and fail
    assert preload.probe(["pkg", "pkg.sub"], roots)["ok"] == []


def test_probe_all_settles_every_module_in_one_round(dirs):
    # Stopping at the first module with a thread left the rest for the next reload: one
    # more bad module found per save, each time paying for a probe.
    lib, _proj, roots = dirs
    spin = "import threading, time\nthreading.Thread(target=time.sleep, args=(5,), daemon=True).start()\n"
    (lib / "clean_a.py").write_text("")
    (lib / "spins_1.py").write_text(spin)
    (lib / "clean_b.py").write_text("import clean_a\n")
    (lib / "spins_2.py").write_text(spin)
    (lib / "clean_c.py").write_text("")
    (lib / "uses_spins.py").write_text("import spins_1\n")
    names = ["clean_a", "spins_1", "clean_b", "spins_2", "clean_c", "uses_spins"]
    result = preload.probe_all(names, roots)
    assert result["ok"] == ["clean_a", "clean_b", "clean_c"]
    assert result["threaded"] == ["spins_1", "spins_2", "uses_spins"]


def test_cache_is_dropped_when_the_environment_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    def load():
        cache = preload.Cache(tmp_path / "proj")
        return cache.modules, cache.bad

    preload.Cache(tmp_path / "proj").save(["ninja"], ["needs_setup"])
    assert load() == (["ninja"], ["needs_setup"])
    path = preload.Cache(tmp_path / "proj").path
    with open(path) as f:
        data = json.load(f)
    with open(path, "w") as f:
        json.dump({**data, "env": "a package was upgraded"}, f)
    assert load() == ([], [])


def test_thread_counting_sees_live_threads_only():
    import threading
    import time

    base = preload.thread_counts()
    assert preload.os_thread_count() >= 1
    t = threading.Thread(target=time.sleep, args=(0.3,))
    t.start()
    assert preload.more_threads(base)
    t.join()
    assert not preload.more_threads(base)  # a finished thread doesn't make a fork unsafe


def test_a_fork_has_one_os_thread():
    preload.os_thread_count()  # initialized in the parent, as in the zygote
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.write(w, str(preload.os_thread_count()).encode())
        os._exit(0)
    os.close(w)
    os.waitpid(pid, 0)
    assert os.read(r, 16) == b"1"


def test_a_thread_pool_that_finished_is_not_counted_as_a_thread():
    # A just-joined thread can linger in the OS count; it must not keep a module out.
    from concurrent.futures import ThreadPoolExecutor

    for _ in range(50):
        base = preload.thread_counts()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: 1).result()
        assert not preload.more_threads(base)
