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
    except BaseException as e:
        return e
    raise AssertionError(f"{name} imported")


def test_a_failure_raised_in_project_code_is_blamed_on_that_file(dirs):
    lib, proj, roots = dirs
    (proj / "broken_settings.py").write_text("X = (\n")
    (proj / "undefined_settings.py").write_text("X = undefined\n")
    (lib / "reads_settings.py").write_text("import undefined_settings\n")
    assert preload.blame(failure("broken_settings"), roots) == os.path.realpath(
        proj / "broken_settings.py"
    )
    assert preload.blame(failure("reads_settings"), roots) == os.path.realpath(
        proj / "undefined_settings.py"
    )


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


def settings_that_start_a_thread(lib, proj, monkeypatch):
    # like sentry_sdk.init() or logfire.configure() in settings.py
    (proj / "threaded_settings.py").write_text(
        "import threading, time\n"
        "threading.Thread(target=time.sleep, args=(5,), daemon=True).start()\n"
        "DEBUG = True\nSECRET_KEY = 'x'\n"
    )
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "threaded_settings")
    reads = "from django.conf import settings\nX = settings.DEBUG\n"
    (lib / "clean_a.py").write_text("")
    (lib / "reads_then_fails.py").write_text(reads + "raise RuntimeError\n")  # thread outlives it
    (lib / "clean_b.py").write_text("")
    (lib / "reads_settings.py").write_text(reads)
    (lib / "swallows.py").write_text(
        "try:\n    " + reads.replace("\n", "\n    ") + "\nexcept Exception:\n    pass\n"
    )
    (lib / "clean_c.py").write_text("")
    # like ninja: registers a URL converter, then reads settings; registering again fails
    (lib / "registry.py").write_text(
        "names = set()\n\n\ndef add(n):\n    if n in names:\n"
        "        raise ValueError('already registered')\n    names.add(n)\n"
    )
    (lib / "registers.py").write_text("import registry\n\nregistry.add('x')\n" + reads)
    (lib / "uses_registers.py").write_text("import registers\n")
    return [
        "registry",
        "clean_a",
        "reads_then_fails",
        "clean_b",
        "reads_settings",
        "swallows",
        "registers",
        "uses_registers",
        "clean_c",
    ]


def test_settings_that_start_a_thread_cost_one_more_round_not_one_per_module(dirs, monkeypatch):
    lib, proj, roots = dirs
    names = settings_that_start_a_thread(lib, proj, monkeypatch)
    rounds = []
    real = preload.probe
    monkeypatch.setattr(preload, "probe", lambda *a, **k: rounds.append(k) or real(*a, **k))
    result = preload.probe_all(names, roots)
    assert result["ok"] == ["registry", "clean_a", "clean_b", "clean_c"]
    assert result["needs_settings"] == [
        "reads_then_fails",
        "reads_settings",
        "swallows",
        "registers",
        "uses_registers",
    ]
    assert result["threaded"] == [] and result["settings_threads"]
    assert [r["block_settings"] for r in rounds] == [False, True]
    # what to tell the developer: the settings line that started it, and whose thread it is
    assert [(s["line"], s["package"]) for s in result["thread_starts"]] == [(2, "time")]


def test_the_message_says_what_in_settings_starts_threads(tmp_path):
    from dj_spry.zygote import settings_threads_message

    settings = str(tmp_path / "config" / "settings.py")
    starts = [
        {"line": 526, "package": "opentelemetry", "name": "OtelBatchSpanRecordProcessor"},
        {"line": 479, "package": "sentry_sdk", "name": "sentry-sdk.BackgroundWorker"},
        {"line": 526, "package": "opentelemetry", "name": "OtelPeriodicExportingMetricReader"},
    ]
    message = settings_threads_message(233, starts, settings, str(tmp_path))
    assert message.startswith(
        "config/settings.py:479, 526 start threads (opentelemetry, sentry_sdk), so 233"
    )
    assert "AppConfig.ready()" in message
    # a later pass, or a native thread: no details, still a reason
    assert settings_threads_message(3, [], settings, str(tmp_path)) == (
        "skip preloading 3 library modules that read settings at import (your settings start a thread)"
    )


def test_learning_stops_between_rounds_when_a_reload_is_waiting(dirs, monkeypatch):
    lib, proj, roots = dirs
    names = settings_that_start_a_thread(lib, proj, monkeypatch)
    result = preload.probe_all(names, roots, interrupted=lambda: True)
    settled = {*result["ok"], *result["failed"], *result["threaded"], *result["needs_settings"]}
    assert settled == {
        "registry",
        "clean_a",
        "reads_then_fails",
    }  # the rest wait for the next report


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


def test_thread_counting_sees_threads_python_does_not_track():
    # stands in for a native thread (a C library's): threading never hears of it
    import _thread
    import threading
    import time

    base = preload.thread_counts()
    done = threading.Event()
    _thread.start_new_thread(done.wait, ())
    try:
        assert threading.active_count() == base[0]
        assert preload.more_threads(base)
    finally:
        done.set()
    time.sleep(0.2)


def test_debuggers_are_never_preloaded():
    # a debugpy forked from the zygote crashes when the server calls debugpy.listen()
    roots = ("/venv/site-packages",)
    names = [
        "debugpy",
        "debugpy.server.api",
        "pydevd",
        "_pydevd_bundle.pydevd_comm",
        "django_browser_reload.views",
    ]
    report = [[n, f"/venv/site-packages/{n.replace('.', '/')}.py"] for n in names]
    assert preload.candidates(report, roots, set(), preload.NEVER_PRELOAD) == []


def test_a_fork_has_one_os_thread():
    preload.os_thread_count()  # initialized in the parent, as in the zygote
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        import _thread
        import threading

        before = preload.os_thread_count()
        done = threading.Event()
        _thread.start_new_thread(done.wait, ())  # Python's count can't see it: the OS's must
        os.write(w, f"{before} {preload.os_thread_count()}".encode())
        done.set()
        os._exit(0)
    os.close(w)
    os.waitpid(pid, 0)
    assert os.read(r, 16) == b"1 2"


def test_a_thread_pool_that_finished_is_not_counted_as_a_thread():
    # A just-joined thread can linger in the OS count; it must not keep a module out.
    from concurrent.futures import ThreadPoolExecutor

    for _ in range(50):
        base = preload.thread_counts()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: 1).result()
        assert not preload.more_threads(base)


def test_the_learned_cache_survives_a_rebuild_with_the_same_packages(tmp_path, monkeypatch):
    # A Docker image build or a fresh virtualenv: new site-packages mtimes, same packages.
    site = tmp_path / "site-packages"
    site.mkdir()
    (site / "Django-5.2.1.dist-info").mkdir()
    (site / "_editable.pth").write_text("/src/lib\n")
    monkeypatch.setattr(preload, "site_roots", lambda: (str(site),))
    project = tmp_path / "proj"
    project.mkdir()
    preload.Cache(str(project)).save(["rest_framework"], ["ddtrace"])
    key = preload.installed()
    os.utime(site, ns=(1, 1))
    (site / "Django-5.2.1.dist-info" / "RECORD").write_text("")
    assert preload.installed() == key
    cache = preload.Cache(str(project))
    assert (cache.modules, cache.bad) == (["rest_framework"], ["ddtrace"])
    (site / "_editable.pth").write_text("/src/other\n")
    assert preload.installed() != key
    (site / "_editable.pth").write_text("/src/lib\n")
    (site / "Django-5.2.1.dist-info").rename(site / "Django-5.2.2.dist-info")
    upgraded = preload.installed()
    assert upgraded != key
    # A git dependency at another commit, same version
    (site / "Django-5.2.2.dist-info" / "direct_url.json").write_text(
        '{"vcs_info": {"commit_id": "abc"}}'
    )
    assert preload.installed() != upgraded
