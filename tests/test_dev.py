"""End to end: run dj-spry on a copy of the example project and edit files under it."""

import contextlib
import glob
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import django
import pytest
from harness import Server, copy_example, edit, free_port, get, wait_for

from dj_spry import child, state

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="dj-spry needs os.fork()")


@pytest.fixture
def project(tmp_path):
    return copy_example(tmp_path / "proj")


@pytest.fixture
def server(project):
    with Server(project) as s:
        yield s


def pid(server):
    return get(server.port, "/pid/")[1]


def wait_learned(server, timeout=20):
    """Until the zygote has preloaded what the first server child imported."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(
            p.endswith(os.path.join("ninja", "__init__.py"))
            for p in server.zygote().get("pinned", [])
        ):
            return
        time.sleep(0.05)
    raise AssertionError(f"zygote never learned the library modules:\n{server.output()}")


def alive(p):
    try:
        os.kill(p, 0)
    except ProcessLookupError:
        return False
    return True


def test_serves_the_project(server):
    assert get(server.port, "/") == (200, "v1")
    assert get(server.port, "/drf/")[0] == 200
    assert get(server.port, "/api/ping")[1] == '{"pong": true}'
    assert (
        "development server at http://" in server.output()
    )  # stock runserver ran (6.1 adds "WSGI")


def test_runserver_output_and_env_match_stock(server, project):
    out = server.output()
    assert "System check identified no issues" in out
    # stock serves from the reloader's inner process, which sees RUN_MAIN
    edit(
        project / "shop/views.py",
        "return HttpResponse(MESSAGE)",
        'return HttpResponse(os.environ.get("RUN_MAIN"))',
    )
    wait_for(server.port, "/", lambda s, b: b == "true")


def test_editing_a_view_reloads_in_a_new_process(server, project):
    before = pid(server)
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
    wait_for(server.port, "/", lambda s, b: b == "v2")
    assert pid(server) != before


def test_editing_a_template_does_not_restart(server, project):
    before = pid(server)
    assert get(server.port, "/page/")[1].strip() == "<p>template one</p>"
    (project / "templates/page.html").write_text("<p>template two</p>\n")
    wait_for(server.port, "/page/", lambda s, b: b.strip() == "<p>template two</p>")
    assert pid(server) == before


def test_editing_settings_preloaded_by_a_library_restarts_the_zygote(server, project):
    wait_learned(server)
    z = server.zygote()
    settings_file = os.path.realpath(project / "example_project/settings.py")
    # django-ninja reads settings when imported, so the zygote has settings.py loaded
    assert settings_file in z["pinned"]
    edit(project / "example_project/settings.py", 'GREETING = "hello"', 'GREETING = "bonjour"')
    wait_for(server.port, "/greeting/", lambda s, b: b == "bonjour")
    assert server.zygote()["pid"] != z["pid"]


def test_library_preloads_are_used_after_learning(server, project):
    wait_learned(server)
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
    wait_for(server.port, "/", lambda s, b: b == "v2")
    assert get(server.port, "/api/ping")[0] == 200


def test_syntax_error_answers_503_then_recovers(server, project):
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v1" +')
    _status, body = wait_for(server.port, "/", lambda s, b: s == 503)
    assert "dj-spry" in body and "exited" in body
    edit(project / "shop/views.py", 'MESSAGE = "v1" +', 'MESSAGE = "v3"')
    wait_for(server.port, "/", lambda s, b: b == "v3")


def test_error_in_a_module_imported_later_is_watched(server, project):
    # break urls.py's import of a new module; fixing the *new* module must reload
    (project / "shop/extra.py").write_text("VALUE = (\n")
    edit(
        project / "example_project/urls.py",
        "from shop import views",
        "from shop import views, extra",
    )
    wait_for(server.port, "/", lambda s, b: s == 503)
    (project / "shop/extra.py").write_text("VALUE = 1\n")
    wait_for(server.port, "/", lambda s, b: s == 200 and b == "v1")


def test_a_module_first_imported_by_a_request_reloads_when_edited(project):
    # An import inside a view runs on the first request, not at startup; stock watches it once
    # imported.
    (project / "shop/lazy.py").write_text('VALUE = "lazy1"\n')
    edit(
        project / "shop/views.py",
        "def message(request):\n    return HttpResponse(MESSAGE)",
        "def message(request):\n    from shop import lazy\n\n    return HttpResponse(lazy.VALUE)",
    )
    with Server(project) as server:
        assert get(server.port, "/") == (200, "lazy1")
        time.sleep(0.2)  # the report after that request
        (project / "shop/lazy.py").write_text('VALUE = "lazy2"\n')
        wait_for(server.port, "/", lambda s, b: b == "lazy2")


def test_unrelated_files_do_not_restart(server, project):
    before = pid(server)
    (project / "notes.txt").write_text("hello")
    (project / "scratch.py").write_text("x = 1\n")  # never imported
    time.sleep(1.0)
    assert pid(server) == before


def test_requests_during_a_reload_wait_instead_of_failing(server, project):
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
    # the socket stays open in the zygote, so no "connection refused" window
    failures = 0
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if get(server.port, "/")[1] == "v2":
                break
        except ConnectionRefusedError:
            failures += 1
    assert failures == 0


def test_requests_during_a_zygote_restart_wait_instead_of_failing(server, project):
    wait_learned(server)
    edit(project / "example_project/settings.py", 'GREETING = "hello"', 'GREETING = "bonjour"')
    # the supervisor holds the socket, so a new zygote doesn't mean a closed port
    errors = []
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if get(server.port, "/greeting/")[1] == "bonjour":
                break
        except OSError as e:
            errors.append(e)
    assert errors == []


def test_a_request_in_flight_during_a_reload_finishes(server, project):
    slow = {}

    def request():
        slow["response"] = get(server.port, "/slow/?s=1.5")
        slow["at"] = time.monotonic()

    t = threading.Thread(target=request)
    t.start()
    time.sleep(0.3)  # the old child is in the view now
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
    wait_for(server.port, "/", lambda s, b: b == "v2")
    new_child_at = time.monotonic()
    t.join(10)
    assert slow["response"] == (200, "v1")  # the old child finished it with the old code
    assert new_child_at < slow["at"]  # and the new child didn't wait for it


def test_server_sees_stock_argv(server):
    # settings often test `"runserver" in sys.argv`
    assert get(server.port, "/argv/")[1] == f"manage.py runserver 127.0.0.1:{server.port}"


def test_child_exits_when_the_zygote_dies(server):
    zygote_pid, child_pid = server.zygote()["pid"], int(pid(server))
    os.kill(zygote_pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not alive(child_pid)  # not an orphan serving old code
    wait_for(
        server.port, "/", lambda s, b: s == 200 and b == "v1"
    )  # the supervisor started another
    assert int(pid(server)) != child_pid


def test_an_idle_connection_does_not_get_the_503_meant_for_requests(server, project):
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v1" +')
    wait_for(server.port, "/", lambda s, b: s == 503)
    # a browser's preconnect: the zygote accepts it, it never sends a request
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as idle:
        time.sleep(0.3)
        edit(project / "shop/views.py", 'MESSAGE = "v1" +', 'MESSAGE = "v3"')
        wait_for(server.port, "/", lambda s, b: b == "v3")
        assert idle.recv(100) == b""  # closed when the child started, not answered


def test_broken_settings_do_not_keep_libraries_out_for_good(server, project):
    wait_learned(server)
    settings = project / "example_project/settings.py"
    edit(settings, 'GREETING = "hello"', 'GREETING = "hello" +')
    wait_for(server.port, "/greeting/", lambda s, b: s == 503)
    edit(settings, 'GREETING = "hello" +', 'GREETING = "bonjour"')
    wait_for(server.port, "/greeting/", lambda s, b: b == "bonjour")
    wait_learned(server)  # ninja is preloaded again
    (cache,) = glob.glob(os.path.join(server.cache_dir, "[0-9a-f]" * 16 + ".json"))
    with open(cache) as f:
        assert not [
            m for m in json.load(f)["bad"] if m.split(".")[0] in ("ninja", "rest_framework")
        ]


class Events:
    """django-browser-reload's event stream, as the browser reads it."""

    def __init__(self, port):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.conn.request("GET", "/__reload__/events/", headers={"Accept": "text/event-stream"})
        self.response = self.conn.getresponse()
        assert self.response.status == 200

    def next(self):
        """The next message, or None once the server closed the stream."""
        while line := self.response.readline():
            if line.startswith(b"data: "):
                return json.loads(line[6:])
        return None

    def close(self):
        self.conn.close()


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [("static/site.css", "black", "red"), ("templates/page.html", "one", "two")],
)
def test_static_and_template_edits_tell_the_browser_without_a_restart(
    server, project, path, old, new
):
    before = pid(server)
    events = Events(server.port)
    try:
        assert events.next()["type"] == "ping"
        edit(project / path, old, new)
        deadline = time.monotonic() + 5
        while (
            (message := events.next()) and message["type"] == "ping" and time.monotonic() < deadline
        ):
            pass
        assert message == {"type": "reload"}  # sent by browser-reload's file_changed receiver
    finally:
        events.close()
    assert pid(server) == before


def test_python_edit_ends_the_event_stream_at_once_and_changes_the_version(server, project):
    wait_learned(server)  # browser-reload must not be preloaded: each process needs its own version
    for i in (1, 2):
        events = Events(server.port)
        try:
            version = events.next()["versionId"]
            edit(project / "shop/views.py", f'MESSAGE = "v{i}"', f'MESSAGE = "v{i + 1}"')
            t = time.monotonic()
            while events.next() is not None:
                pass
            # the old child doesn't hold the stream open for the drain: the browser reconnects now
            assert time.monotonic() - t < child.DRAIN_SECONDS
        finally:
            events.close()
        wait_for(server.port, "/", lambda s, b, i=i: b == f"v{i + 1}")
        events = Events(server.port)
        try:
            assert events.next()["versionId"] != version
        finally:
            events.close()


def test_a_watched_file_no_receiver_handles_restarts_the_server(server, project):
    before = pid(server)
    (project / "watched.txt").write_text("two\n")  # added to extra_files by shop's receiver
    wait_for(server.port, "/pid/", lambda s, b: s == 200 and b != before)


def reload_view(server, project, n):
    """Edit the view to MESSAGE v{n}; return once a new server child serves it and has reported."""
    views = project / "shop/views.py"
    views.write_text(views.read_text().replace(f'MESSAGE = "v{n - 1}"', f'MESSAGE = "v{n}"'))
    wait_for(server.port, "/", lambda s, b: b == f"v{n}")
    child_pid = int(pid(server))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        rep = state.read_json(str(server.state_dir), state.CHILD_REPORT) or {}
        if rep.get("pid") == child_pid:
            return rep
        time.sleep(0.02)
    raise AssertionError(f"child {child_pid} never reported")


def test_url_lookups_are_memoized_across_reloads(server, project):
    status, body = get(server.port, "/admin/login/")
    assert status == 200 and 'action="/admin/login/"' in body
    deadline = time.monotonic() + 5  # saved just after the response
    while not (memo := glob.glob(os.path.join(server.cache_dir, "*-urls.json"))):
        assert time.monotonic() < deadline, "no URL memo saved after a request that reversed URLs"
        time.sleep(0.02)
    patterns = json.loads(Path(memo[0]).read_text())["patterns"]
    assert any("admin" in p for p in patterns)
    reload_view(server, project, 2)

    def page(body):
        return re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", body)

    status2, body2 = get(server.port, "/admin/login/")  # URLs reversed from the memo
    assert (status2, page(body2)) == (status, page(body))


def manage(project, *args):
    env = dict(os.environ, DJANGO_SETTINGS_MODULE="example_project.settings")
    subprocess.run([sys.executable, "manage.py", *args, "-v0"], cwd=project, env=env, check=True)


def test_migration_check_is_skipped_only_while_nothing_changed(project):
    # Skipped and its warning replayed while its inputs are unchanged: the same text, always.
    manage(project, "migrate")
    notice = "unapplied migration(s)"
    two, one = "You have 2 unapplied migration(s)", "You have 1 unapplied migration(s)"
    with Server(project) as s:
        assert notice not in s.output()
        assert reload_view(s, project, 2)["migration_check_skipped"] is True  # first child checked
        manage(project, "makemigrations", "shop")  # new migration files, imported by nothing
        manage(project, "makemigrations", "shop", "--empty")
        assert reload_view(s, project, 3)["migration_check_skipped"] is False
        assert s.output().count(two) == 1
        assert reload_view(s, project, 4)["migration_check_skipped"] is True
        assert s.output().count(two) == 2  # replayed
        manage(
            project, "migrate", "shop", "0001"
        )  # as from another terminal: only the database changes
        assert reload_view(s, project, 5)["migration_check_skipped"] is False
        assert reload_view(s, project, 6)["migration_check_skipped"] is True
        assert s.output().count(one) == 2
        manage(project, "migrate")
        assert reload_view(s, project, 7)["migration_check_skipped"] is False
        assert reload_view(s, project, 8)["migration_check_skipped"] is True
        assert s.output().count(notice) == 4
        manage(project, "migrate", "shop", "zero")  # only the database changes, files don't
        assert reload_view(s, project, 9)["migration_check_skipped"] is False
        assert s.output().count(two) == 3


def test_installing_a_package_starts_a_fresh_zygote(project, tmp_path):
    # What an editable install adds: a .pth file. Only a new interpreter reads it, as under
    # stock, where the next restart is one.
    import sysconfig

    (tmp_path / "pkgs").mkdir()
    (tmp_path / "pkgs/djdev_pth_probe.py").write_text("VALUE = 'installed'\n")
    with open(project / "shop/views.py", "a") as f:
        f.write(
            "\n\ndef probe(request):\n    try:\n        import djdev_pth_probe\n    except ImportError:\n"
            "        return HttpResponse('missing')\n    return HttpResponse(djdev_pth_probe.VALUE)\n"
        )
    edit(
        project / "example_project/urls.py",
        "urlpatterns = [",
        'urlpatterns = [\n    path("probe/", views.probe),',
    )
    pth = Path(sysconfig.get_paths()["purelib"]) / "zz_djdev_test_probe.pth"
    try:
        with Server(project) as s:
            assert get(s.port, "/probe/") == (200, "missing")
            pth.write_text(f"{tmp_path / 'pkgs'}\n")
            wait_for(s.port, "/probe/", lambda st, b: b == "installed", timeout=15)
            assert "installed packages changed" in s.output()
    finally:
        pth.unlink(missing_ok=True)


def test_dotenv_edits_restart_with_new_settings(project):
    # Settings read dotenv files; django-ninja loads settings in the zygote, so only a new
    # zygote sees a change.
    (project / ".env").write_text("from-env\n")
    with open(project / "example_project/settings.py", "a") as f:
        f.write(
            "\nGREETING = (BASE_DIR / '.env').read_text().strip()\n"
            "if (BASE_DIR / '.env.local').exists():\n"
            "    GREETING = (BASE_DIR / '.env.local').read_text().strip()\n"
        )
    with Server(project) as s:
        assert get(s.port, "/greeting/") == (200, "from-env")
        (project / ".env").write_text("edited\n")
        wait_for(s.port, "/greeting/", lambda st, b: b == "edited")
        (project / ".env.local").write_text("local\n")  # dotenvx-style, created while running
        wait_for(s.port, "/greeting/", lambda st, b: b == "local")


def test_watch_option_restarts_on_files_outside_the_project(project, tmp_path):
    present, missing = tmp_path / "shared.cfg", tmp_path / "later.cfg"
    present.write_text("shared\n")
    with open(project / "example_project/settings.py", "a") as f:
        f.write(
            f"\nfrom pathlib import Path as _P\n"
            f"GREETING = _P({str(present)!r}).read_text().strip()\n"
            f"if _P({str(missing)!r}).exists():\n"
            f"    GREETING = _P({str(missing)!r}).read_text().strip()\n"
        )
    with Server(project, extra=["--watch", str(present), "--watch", str(missing)]) as s:
        assert get(s.port, "/greeting/") == (200, "shared")
        present.write_text("shared-edited\n")  # exists at start: OS events
        wait_for(s.port, "/greeting/", lambda st, b: b == "shared-edited")
        missing.write_text("created\n")  # missing at start: polled
        wait_for(s.port, "/greeting/", lambda st, b: b == "created")


def test_code_outside_the_project_reloads_like_stock(project, tmp_path, monkeypatch):
    # An editable install of a library you work on (recorded in direct_url.json: OS events), and
    # code reached through PYTHONPATH or a .pth file (polled). Stock watches every loaded module.
    site, edlib, plainlib = tmp_path / "site", tmp_path / "edlib", tmp_path / "plainlib"
    (edlib / "edpkg").mkdir(parents=True)
    (plainlib / "plainpkg").mkdir(parents=True)
    (edlib / "edpkg/__init__.py").write_text('VALUE = "ed1"\n')
    (plainlib / "plainpkg/__init__.py").write_text('VALUE = "plain1"\n')
    info = site / "edpkg-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: edpkg\nVersion: 1.0\n")
    (info / "direct_url.json").write_text(
        json.dumps({"url": edlib.as_uri(), "dir_info": {"editable": True}})
    )
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(map(str, (site, edlib, plainlib))))
    edit(
        project / "shop/views.py",
        "def message(request):\n    return HttpResponse(MESSAGE)",
        "def message(request):\n    import edpkg, plainpkg\n\n    return HttpResponse(edpkg.VALUE + plainpkg.VALUE)",
    )
    edit(
        project / "shop/views.py",
        "import os\n",
        "import os\n\nimport edpkg  # noqa: F401\nimport plainpkg  # noqa: F401\n",
    )
    with Server(project) as s:
        assert get(s.port, "/") == (200, "ed1plain1")
        listed = [
            line for line in s.output().splitlines() if "also watching editable installs:" in line
        ]
        assert listed and os.path.realpath(edlib) in listed[0]
        (edlib / "edpkg/__init__.py").write_text('VALUE = "ed2"\n')
        wait_for(s.port, "/", lambda st, b: b == "ed2plain1")
        (plainlib / "plainpkg/__init__.py").write_text('VALUE = "plain2"\n')
        wait_for(s.port, "/", lambda st, b: b == "ed2plain2")


def test_cache_lives_in_the_project_and_is_never_committed(server, project):
    wait_learned(server)
    cache = project / ".dj_spry_cache"
    assert (
        (cache / "CACHEDIR.TAG")
        .read_text()
        .startswith("Signature: 8a477f597d28d172789f06886806bc55")
    )
    assert glob.glob(str(cache / "*.json"))
    assert not (project / ".cache-home").exists()  # the fallback wasn't used
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=project,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ".dj_spry_cache" not in status.stdout
    assert "shop/views.py" in status.stdout  # git does see the project


def test_cache_writes_are_not_changes_even_when_the_project_watches_everything(project):
    # A receiver watching the whole project: the cache written while serving must not count.
    with open(project / "shop/apps.py", "a") as f:
        f.write(
            "\n\ndef watch_all(sender, **kwargs):\n"
            "    sender.watch_dir(Path(__file__).resolve().parent.parent, '**/*.json')\n\n\n"
            "autoreload_started.connect(watch_all)\n"
        )
    with Server(project) as s:
        wait_learned(s)
        assert get(s.port, "/admin/login/")[0] == 200  # saves the URL memo
        first = pid(s)
        time.sleep(3)
        assert pid(s) == first, s.output()


def test_a_same_size_edit_within_the_same_second_is_not_served_stale(server, project):
    # A .pyc is trusted while the source's mtime (whole seconds) and size match: stock would
    # run v2's bytecode for v3 here.
    views = project / "shop/views.py"
    edit(views, 'MESSAGE = "v1"', 'MESSAGE = "v2"')
    wait_for(server.port, "/", lambda s, b: b == "v2")
    first = views.stat()
    edit(views, 'MESSAGE = "v2"', 'MESSAGE = "v3"')
    os.utime(views, ns=(first.st_atime_ns, first.st_mtime_ns))  # deterministic "same second"
    wait_for(server.port, "/", lambda s, b: b == "v3", timeout=5)


def test_a_library_that_ran_a_thread_at_import_can_be_preloaded(project):
    # Like OpenTelemetry's SDK (logfire): a thread pool runs during import and is gone after.
    # On macOS, a child forked from a process that ever had a thread aborts when it first
    # initializes an Objective-C class, which proxy lookup (requests, httpx, urllib) does.
    import sysconfig

    lib = Path(sysconfig.get_paths()["purelib"]) / "zz_djspry_transient_thread.py"
    lib.write_text(
        "from concurrent.futures import ThreadPoolExecutor\n\n"
        "with ThreadPoolExecutor(max_workers=1) as pool:\n"
        "    VALUE = pool.submit(lambda: 'ran').result()\n"
    )
    with open(project / "shop/views.py", "a") as f:
        f.write(
            "\n\nimport urllib.request\n\nimport zz_djspry_transient_thread\n\n\n"
            "def proxies(request):\n    urllib.request.getproxies()\n"
            "    return HttpResponse(zz_djspry_transient_thread.VALUE)\n"
        )
    edit(
        project / "example_project/urls.py",
        "urlpatterns = [",
        'urlpatterns = [\n    path("proxies/", views.proxies),',
    )
    try:
        with Server(project) as s:
            assert get(s.port, "/proxies/") == (200, "ran")
            deadline = time.monotonic() + 20
            while str(lib) not in s.zygote().get("pinned", []):  # preloaded after learning
                assert time.monotonic() < deadline, s.output()
                time.sleep(0.05)
            edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
            wait_for(s.port, "/", lambda st, b: b == "v2")
            assert get(s.port, "/proxies/") == (200, "ran"), s.output()
    finally:
        lib.unlink(missing_ok=True)


def test_a_save_that_changes_nothing_does_not_reload(server, project):
    wait_learned(server)  # the server has reported; its files are hashed
    before, zygote = pid(server), server.zygote()["pid"]
    for f in (
        project / "shop/views.py",
        project / "example_project/settings.py",
    ):  # child, preloader
        f.write_text(f.read_text())
        deadline = time.monotonic() + 2
        while f"{f.name} saved unchanged" not in server.output():
            assert time.monotonic() < deadline, server.output()
            time.sleep(0.05)
    assert pid(server) == before and server.zygote()["pid"] == zygote
    edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
    wait_for(server.port, "/", lambda s, b: b == "v2")


def test_a_first_save_of_dotenv_or_watch_files_that_changes_nothing_does_not_restart(
    project, tmp_path
):
    # These restart the preloader (about a second), so they are hashed at startup.
    (project / ".env").write_text("A=1\n")
    shared = tmp_path / "shared" / "app.cfg"
    shared.parent.mkdir()
    shared.write_text("x\n")
    with Server(project, extra=["--watch", str(shared.parent)]) as s:
        assert get(s.port, "/")[0] == 200
        zygote = s.zygote()["pid"]
        for f in (project / ".env", shared):
            f.write_text(f.read_text())
            deadline = time.monotonic() + 2
            while f"{f.name} saved unchanged" not in s.output():
                assert time.monotonic() < deadline, s.output()
                time.sleep(0.05)
        assert s.zygote()["pid"] == zygote and "starting a new preloader" not in s.output()


def test_while_the_server_is_down_any_save_retries(server, project):
    views = project / "shop/views.py"
    edit(views, 'MESSAGE = "v1"', 'MESSAGE = "v1" +')
    wait_for(server.port, "/", lambda s, b: s == 503)
    retries = server.output().count("views.py changed, reloading")
    views.write_text(views.read_text())  # unchanged, but the server is down: try again
    deadline = time.monotonic() + 3
    while server.output().count("views.py changed, reloading") == retries:
        assert time.monotonic() < deadline, server.output()
        time.sleep(0.05)


def test_settings_that_start_a_thread_keep_their_readers_out_until_they_change(project):
    # sentry_sdk.init() / logfire.configure() in settings: modules that read settings at import
    # can't be preloaded, and finding them must not take a round each (it took 46 s).
    settings = project / "example_project/settings.py"
    with open(settings, "a") as f:
        f.write(
            "\nimport threading as _t, time as _time\n"
            "_t.Thread(target=lambda: _time.sleep(10**6), daemon=True).start()  # THREAD\n"
        )
    with Server(project) as s:
        deadline = time.monotonic() + 20
        while "read settings at import" not in s.output():
            assert time.monotonic() < deadline, s.output()
            time.sleep(0.05)
        assert "would start a new thread" not in s.output(), s.output()
        line = (
            settings.read_text()
            .splitlines()
            .index("_t.Thread(target=lambda: _time.sleep(10**6), daemon=True).start()  # THREAD")
        )
        assert f"example_project/settings.py:{line + 1} start threads" in s.output(), s.output()
        edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
        wait_for(s.port, "/", lambda st, b: b == "v2")
        pinned = s.zygote()["pinned"]
        assert str(settings.resolve()) in pinned  # a change to them tries again
        assert not any(
            p.endswith(os.path.join("ninja", "conf.py")) for p in pinned
        )  # reads settings
        # Without the thread, a fresh zygote preloads them.
        edit(
            settings,
            "_t.Thread(target=lambda: _time.sleep(10**6), daemon=True).start()  # THREAD",
            "",
        )
        wait_learned(s)


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(
            "stock",
            marks=pytest.mark.skipif(
                django.VERSION < (6, 0), reason="stock's reloader passes -u on from Django 6.0"
            ),
        ),
        "manage.py dev",
    ],
)
def test_python_u_makes_a_print_in_a_view_show_at_once(project, mode):
    # `python -u manage.py runserver` behind a pipe (concurrently, honcho, a log file): a
    # print() reaches it at once. The processes dj-spry starts must keep the flag.
    with open(project / "shop/views.py", "a") as f:
        f.write(
            '\n\ndef noisy(request):\n    print("PRINTED IN VIEW")\n    return HttpResponse("ok")\n'
        )
    edit(
        project / "example_project/urls.py",
        "urlpatterns = [",
        'urlpatterns = [\n    path("noisy/", views.noisy),',
    )
    with Server(project, mode=mode, python_flags=["-u"], unbuffered_env=False) as s:
        assert get(s.port, "/noisy/") == (200, "ok")
        deadline = time.monotonic() + 2
        while "PRINTED IN VIEW" not in s.output():
            assert time.monotonic() < deadline, s.output()
            time.sleep(0.05)


def test_sigterm_stops_every_process(project):
    s = Server(project).start()
    try:
        zygote_pid, child_pid = s.zygote()["pid"], int(pid(s))
        t = time.monotonic()
        os.kill(s.proc.pid, signal.SIGTERM)
        s.proc.wait(10)
        deadline = time.monotonic() + 5
        while (alive(zygote_pid) or alive(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(zygote_pid) and not alive(child_pid)
        # an idle child stops at once: it doesn't sit out the drain timeout
        assert time.monotonic() - t < child.DRAIN_SECONDS
    finally:
        s.stop()


def group_members(pgid):
    out = subprocess.check_output(["ps", "-axo", "pid=,pgid="], text=True)
    return [pid for pid, group in map(str.split, out.splitlines()) if int(group) == pgid]


@pytest.fixture
def default_sigint():
    """Servers started here get SIGINT's default action, even if this run ignores it (`&`)."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


INT, TERM = signal.SIGINT, signal.SIGTERM


@pytest.mark.parametrize(
    ("signals", "delay_ms"),
    [
        ([INT], 0),
        ([TERM], 0),
        # During the cleanup (~10-20 ms), then while Python exits.
        *[([INT, INT], ms) for ms in (2, 5, 10, 15, 20, 30, 40)],
        ([INT, TERM], 15),
        ([TERM, INT], 15),
        ([TERM, TERM], 15),
        ([INT] * 20, 3),
    ],
    ids=lambda v: "+".join(s.name for s in v[:3]) if isinstance(v, list) else f"{v}ms",
)
def test_a_repeated_signal_does_not_interrupt_the_shutdown(
    project, tmp_path, monkeypatch, default_sigint, signals, delay_ms
):
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp))
    s = Server(project, mode="manage.py dev").start()
    try:
        assert list(tmp.glob("dj-spry-*"))
        for i, signum in enumerate(signals):
            if i:
                time.sleep(delay_ms / 1000)
            # macOS: PermissionError if only zombies are left in the group
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(s.proc.pid, signum)
        code = s.proc.wait(10)
        out = s.output()
        assert "Traceback" not in out and "KeyboardInterrupt" not in out, out
        assert code == 0, out
        deadline = time.monotonic() + 5
        while group_members(s.proc.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not group_members(s.proc.pid)
        assert not list(tmp.glob("dj-spry-*"))
    finally:
        s.stop()


@pytest.mark.parametrize("presses", [1, 2])
def test_ctrl_c_does_not_interrupt_the_servers_exit(project, default_sigint, presses):
    # The server is still running its atexit callbacks when the zygote's SIGTERM arrives, and
    # the second Ctrl-C.
    with open(project / "shop/views.py", "a") as f:
        f.write(
            "\n\nimport atexit\nimport time\n\n\n@atexit.register\ndef slow_exit():\n"
            "    print('EXIT STARTED', flush=True)\n    time.sleep(0.5)\n"
            "    print('EXIT FINISHED', flush=True)\n"
        )
    s = Server(project).start()
    try:
        os.killpg(s.proc.pid, signal.SIGINT)
        deadline = time.monotonic() + 5
        while "EXIT STARTED" not in s.output() and time.monotonic() < deadline:
            time.sleep(0.01)
        if presses == 2:
            os.killpg(s.proc.pid, signal.SIGINT)
        code = s.proc.wait(10)
        out = s.output()
        assert "Traceback" not in out, out
        assert "EXIT FINISHED" in out, out
        assert code == 0, out
    finally:
        s.stop()


def test_port_in_use_exits_with_the_stock_message(project):
    import socket

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        s = Server(project)
        s.port = busy.getsockname()[1]
        with pytest.raises(AssertionError):
            s.start()
        try:
            assert s.proc.wait(10) != 0
            assert "That port is already in use." in s.output()
        finally:
            s.stop()


def test_a_runserver_with_its_own_server_stops_with_a_clear_message(project):
    # Like daphne's runserver: not a socketserver, so dj-spry can't hand it the socket.
    commands = project / "ownserver/management/commands"
    commands.mkdir(parents=True)
    for d in (project / "ownserver", project / "ownserver/management", commands):
        (d / "__init__.py").write_text("")
    (commands / "runserver.py").write_text(
        "from django.core.management.commands.runserver import Command as Base\n\n\n"
        "class OwnServer:\n    pass\n\n\n"
        "class Command(Base):\n    server_cls = OwnServer\n"
    )
    edit(
        project / "example_project/settings.py",
        "INSTALLED_APPS = [",
        'INSTALLED_APPS = [\n    "ownserver",',
    )
    s = Server(project)
    try:
        with pytest.raises(AssertionError, match="server exited with 1"):
            s.start()
        out = s.output()
        assert "the runserver command from 'ownserver' uses its own server" in out
        assert "Use `manage.py runserver`" in out
        assert "waiting for a change" not in out
    finally:
        s.stop()


def test_no_preload_mode_still_reloads(project):
    with Server(project, extra=["--no-preload"]) as s:
        edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
        wait_for(s.port, "/", lambda st, b: b == "v2")


if sys.platform == "darwin":

    def test_children_are_forked_not_spawned(server):
        # the child's parent is the zygote, not the supervisor
        import subprocess

        child = int(pid(server))
        ppid = int(subprocess.check_output(["ps", "-o", "ppid=", "-p", str(child)]).strip())
        assert ppid == server.zygote()["pid"]


def test_a_crash_shows_its_error_in_the_browser_and_recovers(server, project):
    views = project / "shop/views.py"
    edit(views, 'MESSAGE = "v1"', 'MESSAGE = "v2" +')
    _status, body = wait_for(server.port, "/", lambda s, b: s == 503)
    assert "SyntaxError" in body and "shop/views.py" in body  # plain text for non-browsers
    page = get_html(server.port, "/")
    assert page[0] == 503
    assert "<pre>" in page[1] and "SyntaxError" in page[1] and "location.reload()" in page[1]
    edit(views, 'MESSAGE = "v2" +', 'MESSAGE = "v2"')
    wait_for(server.port, "/", lambda s, b: b == "v2")


def test_a_failed_system_check_shows_in_the_browser(server, project):
    with open(project / "shop/admin.py", "a") as f:
        f.write(
            "\nadmin.site.unregister(Item)\n\n\n@admin.register(Item)\n"
            "class ItemAdmin(admin.ModelAdmin):\n    list_display = ['missing']\n"
        )
    _status, body = wait_for(server.port, "/", lambda s, b: s == 503)
    assert "SystemCheckError" in body and "admin.E108" in body
    assert "\x1b[" not in body  # no terminal colors


def get_html(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers={"Accept": "text/html,*/*"})
        r = conn.getresponse()
        return r.status, r.read().decode()
    finally:
        conn.close()


def wait_warm(server, timeout=20):
    """Until a warm server (django.setup() done ahead) is ready for the next reload."""
    deadline = time.monotonic() + timeout
    while state.read_json(server.state_dir, state.WARM) is None:
        assert time.monotonic() < deadline, server.output()
        time.sleep(0.05)


def test_the_warm_server_serves_a_view_edit_but_not_after_a_file_it_read_changed(tmp_path):
    project = copy_example(tmp_path / "proj")
    # ready() reads a file no watcher reports: stock's next server reads it again, so must ours.
    (project / "greeting.txt").write_text("hello")
    apps = project / "shop/apps.py"
    apps.write_text(
        apps.read_text().replace(
            "    def ready(self):\n",
            "    def ready(self):\n"
            "        from django.conf import settings\n\n"
            '        settings.GREETING = (Path(__file__).resolve().parent.parent / "greeting.txt").read_text()\n',
        )
    )
    edit(
        project / "shop/views.py",
        "return HttpResponse(MESSAGE)",
        'return HttpResponse(MESSAGE + " " + settings.GREETING)',
    )
    with Server(project) as server:
        wait_for(server.port, "/", lambda s, b: b == "v1 hello")
        wait_learned(server)
        wait_warm(server)
        warm = state.read_json(server.state_dir, state.WARM)["pid"]
        edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
        wait_for(server.port, "/", lambda s, b: b == "v2 hello")
        assert pid(server) == str(warm)
        assert server.output().count("setup done ahead") == 1

        wait_warm(server)
        warm = state.read_json(server.state_dir, state.WARM)["pid"]
        (project / "greeting.txt").write_text("bonjour")  # the warm server read the old one
        edit(project / "shop/views.py", 'MESSAGE = "v2"', 'MESSAGE = "v3"')
        wait_for(server.port, "/", lambda s, b: b == "v3 bonjour")
        assert pid(server) != str(warm)
        assert server.output().count("setup done ahead") == 1

        wait_warm(server)  # a model change: the warm server imported the old models
        warm = state.read_json(server.state_dir, state.WARM)["pid"]
        edit(project / "shop/models.py", "max_length=100", "max_length=101")
        wait_for(server.port, "/", lambda s, b: b == "v3 bonjour" and pid(server) != str(warm))
        assert server.output().count("setup done ahead") == 1


def ppid(p):
    return int(subprocess.check_output(["ps", "-o", "ppid=", "-p", str(p)]).strip())


def test_attaching_debugpy_survives_reloads(tmp_path, monkeypatch):
    # the README's attach snippet: a debugpy forked from the zygote crashes in listen()
    pytest.importorskip("debugpy")
    monkeypatch.setenv(
        "DJ_SPRY_WARM", "0"
    )  # as the README says: the warm server would hold the port
    project = copy_example(tmp_path / "proj")
    debug_port = free_port()
    edit(
        project / "shop/apps.py",
        "        autoreload_started.connect(watch_extra_file)\n",
        "        autoreload_started.connect(watch_extra_file)\n"
        "        import os\n\n"
        '        if os.environ.get("RUN_MAIN"):\n'
        "            import time\n\n"
        "            import debugpy\n\n"
        "            for _ in range(50):  # the previous server may still hold the port\n"
        "                try:\n"
        f'                    debugpy.listen(("127.0.0.1", {debug_port}))\n'
        "                    break\n"
        "                except RuntimeError:\n"
        "                    time.sleep(0.1)\n",
    )
    with Server(project) as server:
        wait_learned(server)
        for old, new in (("v1", "v2"), ("v2", "v3")):
            edit(project / "shop/views.py", f'MESSAGE = "{old}"', f'MESSAGE = "{new}"')
            wait_for(server.port, "/", lambda s, b, new=new: b == new)
        assert not any(
            f.endswith(os.path.join("debugpy", "__init__.py")) for f in server.zygote()["pinned"]
        )
        socket.create_connection(("127.0.0.1", debug_port), timeout=5).close()


def test_the_zygote_never_sets_django_up(server, project):
    # django.setup() would import the project's models and apps into the zygote
    wait_learned(server)
    shop = os.path.join(os.path.realpath(project), "shop", "")
    assert [f for f in server.zygote()["pinned"] if f.startswith(shop)] == []


def test_every_server_is_forked_from_the_zygote_never_from_a_warm_one(server, project):
    # a warm server may have threads its ready() started: forking it would copy only one
    wait_learned(server)
    zygote = server.zygote()["pid"]
    for old, new in (("v1", "v2"), ("v2", "v3")):
        wait_warm(server)
        warm = state.read_json(server.state_dir, state.WARM)["pid"]
        assert ppid(warm) == zygote
        edit(project / "shop/views.py", f'MESSAGE = "{old}"', f'MESSAGE = "{new}"')
        wait_for(server.port, "/", lambda s, b, new=new: b == new)
        serving = int(pid(server))
        assert serving == warm  # the warm server itself serves
        assert ppid(serving) == zygote


def test_a_warm_server_holds_back_its_setup_output_until_it_serves(tmp_path):
    project = copy_example(tmp_path / "proj")
    apps = project / "shop/apps.py"
    apps.write_text(
        apps.read_text().replace(
            "    def ready(self):\n", '    def ready(self):\n        print("ready() ran")\n'
        )
    )
    with Server(project) as server:
        wait_learned(server)
        wait_warm(server)
        assert (
            server.output().count("ready() ran") == 1
        )  # the first server's, not the warm one's yet
        edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
        wait_for(server.port, "/", lambda s, b: b == "v2")
        out = server.output()
        assert out.count("ready() ran") == 2
        last = out.rindex("ready() ran")
        assert out.rindex("shop/views.py changed") < last < out.rindex("setup done ahead")


def test_threads_ready_starts_in_a_warm_server_are_mentioned_once(tmp_path):
    # A scheduler started once (RUN_MAIN) in ready() runs in the serving and the warm server at
    # once.
    project = copy_example(tmp_path / "proj")
    (project / "shop/jobs.py").write_text(
        "import time\n\n\ndef run():\n    while True:\n        time.sleep(1)\n"
    )
    apps = project / "shop/apps.py"
    apps.write_text(
        apps.read_text().replace(
            "    def ready(self):\n",
            "    def ready(self):\n"
            "        import os, threading\n\n"
            "        from shop import jobs\n\n"
            '        if os.environ.get("RUN_MAIN") == "true":\n'
            "            threading.Thread(target=jobs.run, daemon=True).start()\n",
        )
    )
    with Server(project) as server:
        wait_learned(server)
        wait_warm(server)
        edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
        wait_for(server.port, "/", lambda s, b: b == "v2")
        wait_warm(server)
        out = server.output()
        assert out.count("threads started in ready() (shop) also run in the next server") == 1, out


def test_a_warm_server_that_keeps_failing_the_same_way_is_given_up_quietly(tmp_path):
    # ready() binds a fixed port (a metrics endpoint): the serving server holds it, so a server
    # set up ahead can't. Reloads work cold; the failure is said twice, then no more tries.
    project = copy_example(tmp_path / "proj")
    port = free_port()
    apps = project / "shop/apps.py"
    apps.write_text(
        apps.read_text().replace(
            "    def ready(self):\n",
            "    def ready(self):\n"
            "        import os, socket\n\n"
            '        if os.environ.get("RUN_MAIN") == "true":\n'
            "            self.metrics = socket.socket()\n"
            f'            self.metrics.bind(("127.0.0.1", {port}))\n',
        )
    )
    with Server(project) as server:
        wait_learned(server)
        for i in range(2, 6):
            time.sleep(2)  # the next server's setup fails meanwhile
            edit(project / "shop/views.py", f'MESSAGE = "v{i - 1}"', f'MESSAGE = "v{i}"')
            wait_for(server.port, "/", lambda s, b, i=i: b == f"v{i}")
        out = server.output()
        assert (
            out.count("not setting up servers ahead any more: setup failed twice (OSError") == 1
        ), out
        assert out.count("its setup failed") <= 1, out


def test_files_the_warm_server_did_not_find_only_count_once_they_appear(tmp_path):
    project = copy_example(tmp_path / "proj")
    # Package metadata lookups probe files that don't exist; so may ready(), for an optional config.
    apps = project / "shop/apps.py"
    apps.write_text(
        apps.read_text().replace(
            "    def ready(self):\n",
            "    def ready(self):\n"
            "        from django.conf import settings\n\n"
            '        optional = Path(__file__).resolve().parent.parent / "optional.txt"\n'
            '        settings.OPTIONAL = optional.read_text() if optional.exists() else "none"\n'
            "        try:\n"
            "            open(optional).close()\n"
            "        except FileNotFoundError:\n"
            "            pass\n",
        )
    )
    edit(
        project / "shop/views.py",
        "return HttpResponse(MESSAGE)",
        'return HttpResponse(MESSAGE + " " + settings.OPTIONAL)',
    )
    with Server(project) as server:
        wait_learned(server)
        wait_warm(server)
        warm = state.read_json(server.state_dir, state.WARM)["pid"]
        edit(project / "shop/views.py", 'MESSAGE = "v1"', 'MESSAGE = "v2"')
        wait_for(server.port, "/", lambda s, b: b == "v2 none")
        assert pid(server) == str(warm)  # still missing: nothing changed

        wait_warm(server)
        warm = state.read_json(server.state_dir, state.WARM)["pid"]
        (project / "optional.txt").write_text("found")
        edit(project / "shop/views.py", 'MESSAGE = "v2"', 'MESSAGE = "v3"')
        wait_for(server.port, "/", lambda s, b: b == "v3 found")
        assert pid(server) != str(warm)
        assert "optional.txt changed since it was set up" in server.output()
