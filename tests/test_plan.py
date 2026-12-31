"""What the supervisor does for each kind of change (no processes involved)."""

import json
import os

import pytest

from dj_spry import preload, state, supervisor
from dj_spry.supervisor import Supervisor, Watcher, editable_roots, glob_match, plan, segments_match

P = "/proj"
VIEWS, SETTINGS, UNUSED = f"{P}/shop/views.py", f"{P}/proj/settings.py", f"{P}/scripts/tool.py"
TEMPLATE = f"{P}/templates/page.html"
LIB = "/venv/site-packages/ninja/conf.py"
MO = f"{P}/locale/fr/LC_MESSAGES/django.mo"
# what autoreload_started receivers registered: [as registered, real path, globs]
WATCH = {
    "globs": [
        [f"{P}/templates", f"{P}/templates", ["**/*"]],  # Django's template receiver
        [f"{P}/locale", f"{P}/locale", ["**/*.mo"]],  # Django's translation receiver
        ["/tmp/proj/static", f"{P}/static", ["**/*"]],  # registered through a symlink
    ],
    "files": [[f"{P}/config.yaml", f"{P}/config.yaml"]],
}


def decide(paths, *, pinned=(SETTINGS, LIB), ready=True, extra=()):
    return plan(
        set(paths),
        pinned=set(pinned),
        child_files={VIEWS, SETTINGS, LIB},
        watch=WATCH,
        child_ready=ready,
        extra=extra,
    )


def test_imported_module_restarts_the_child():
    assert decide([VIEWS]) == ("child", VIEWS)


def test_file_loaded_by_the_zygote_restarts_the_zygote():
    assert decide([SETTINGS]) == ("zygote", SETTINGS)
    assert decide([VIEWS, LIB]) == ("zygote", LIB)  # the bigger restart wins


def test_settings_not_pinned_restarts_only_the_child():
    assert decide([SETTINGS], pinned=()) == ("child", SETTINGS)


def test_watched_files_go_to_the_child_for_file_changed():
    assert decide([TEMPLATE]) == ("changed", [TEMPLATE])
    assert decide([MO, f"{P}/config.yaml"]) == ("changed", [f"{P}/config.yaml", MO])


def test_watched_files_are_sent_as_the_receiver_registered_them():
    # receivers compare paths (template_dir in file_path.parents): realpaths would not match
    assert decide([f"{P}/static/css/app.css"]) == ("changed", ["/tmp/proj/static/css/app.css"])


def test_globs_match_like_path_glob():
    cases = {
        ("page.html", "**/*"): True,
        ("a/b/page.html", "**/*"): True,
        ("fr/LC_MESSAGES/django.mo", "**/*.mo"): True,
        ("fr/django.po", "**/*.mo"): False,
        ("x.css", "*.css"): True,
        ("a/x.css", "*.css"): False,
        ("a/b/x.css", "a/**/x.css"): True,
    }
    for (rel, pattern), expected in cases.items():
        assert glob_match(rel, pattern) is expected, (rel, pattern)
        assert segments_match(rel.split("/"), pattern.split("/")) is expected, (
            rel,
            pattern,
        )  # Python < 3.13


def test_template_and_module_restart_the_child():
    assert decide([TEMPLATE, VIEWS]) == ("child", VIEWS)


def test_unimported_python_file_is_ignored_while_serving():
    assert decide([UNUSED]) == (None, None)


def test_any_python_file_restarts_when_the_server_is_down():
    # stock watches the file whose import failed; we cannot know which, so any .py
    assert decide([UNUSED], ready=False) == ("child", UNUSED)


def test_template_change_is_ignored_while_the_server_is_down():
    assert decide([TEMPLATE], ready=False) == (None, None)


def test_unwatched_files_are_ignored():
    assert decide([f"{P}/README.md", f"{P}/locale/fr/LC_MESSAGES/django.po"]) == (None, None)


def test_compiled_translations_restart_the_child_while_the_server_is_down():
    assert decide([MO], ready=False) == ("child", MO)


def test_candidates_are_library_modules_not_yet_loaded():
    roots = ("/venv/site-packages", "/usr/lib/python3.14")
    report = [
        ["ninja", "/venv/site-packages/ninja/__init__.py"],
        ["shop.views", "/proj/shop/views.py"],  # project code: never preloaded
        ["json", "/usr/lib/python3.14/json/__init__.py"],  # already loaded
        ["builtins", None],
        ["__main__", "/venv/site-packages/x.py"],
        ["pandas.core", "/venv/site-packages/pandas/core/__init__.py"],  # excluded by prefix
        ["pandasx", "/venv/site-packages/pandasx/__init__.py"],  # not a submodule of pandas
    ]
    got = preload.candidates(report, roots, {"json"}, ["pandas"])
    assert got == ["ninja", "pandasx"]


def test_under_respects_path_boundaries():
    assert preload.under("/venv/site-packages/a.py", ("/venv/site-packages",))
    assert not preload.under("/venv/site-packages-old/a.py", ("/venv/site-packages",))
    assert not preload.under(os.path.join(P, "a.py"), ("/venv/site-packages",))


def test_dotenv_files_restart_the_zygote():
    for name in (".env", ".env.local", ".env.production", ".env.keys"):
        assert decide([f"{P}/{name}"]) == ("zygote", f"{P}/{name}")
        assert decide([f"{P}/{name}"], ready=False) == ("zygote", f"{P}/{name}")
    assert decide([f"{P}/config/.env"]) == ("zygote", f"{P}/config/.env")
    for name in (".envrc", "env.py", ".environment", "x.env"):
        assert decide([f"{P}/{name}"]) == (None, None)


def test_watch_paths_restart_the_zygote():
    extra = ["/etc/app/config.yaml", "/srv/conf"]
    assert decide(["/etc/app/config.yaml"], extra=extra) == ("zygote", "/etc/app/config.yaml")
    assert decide(["/srv/conf/a/b.toml"], extra=extra) == ("zygote", "/srv/conf/a/b.toml")
    assert decide(["/srv/conference.toml"], extra=extra) == (None, None)
    assert decide([f"{P}/config.yaml"], extra=[f"{P}/config.yaml"]) == (
        "zygote",
        f"{P}/config.yaml",
    )


def test_drop_bytecode_removes_every_level_of_that_module_only(tmp_path):
    import importlib.util
    import py_compile

    from dj_spry.supervisor import drop_bytecode

    for name in ("views", "viewsets"):
        (tmp_path / f"{name}.py").write_text("X = 1\n")
        for level in (0, 1):
            py_compile.compile(
                str(tmp_path / f"{name}.py"),
                cfile=importlib.util.cache_from_source(
                    str(tmp_path / f"{name}.py"), optimization=level or ""
                ),
                optimize=level,
            )
    drop_bytecode(str(tmp_path / "views.py"))
    left = sorted(p.name for p in (tmp_path / "__pycache__").iterdir())
    assert left and all(n.startswith("viewsets.") for n in left), left


def test_content_hashes_skip_saves_that_change_nothing(tmp_path):
    import time

    from dj_spry.supervisor import ContentHashes

    f = tmp_path / "views.py"
    f.write_text("A = 1\n")
    hashes = ContentHashes()
    hashes.remember([str(f)], time.time() + 1)
    assert hashes.changed([str(f)]) == set()  # saved as is
    f.write_text("A = 2\n")
    assert hashes.changed([str(f)]) == {str(f)}
    assert hashes.changed([str(f)]) == set()
    f.unlink()
    assert hashes.changed([str(f)]) == {str(f)}


def test_content_hashes_do_not_trust_files_modified_after_the_fork(tmp_path):
    # The server may have loaded the older content: the file's first change must count.
    import time

    from dj_spry.supervisor import ContentHashes

    f = tmp_path / "views.py"
    f.write_text("A = 1\n")
    hashes = ContentHashes()
    hashes.remember([str(f)], time.time() - 60)
    assert hashes.changed([str(f)]) == {str(f)}
    other = tmp_path / "unseen.html"
    other.write_text("x")
    assert ContentHashes().changed([str(other)]) == {str(other)}  # never hashed: counts


def test_content_hashes_do_not_trust_an_edit_that_set_its_mtime_back(tmp_path):
    # The server's report and the next edit can arrive in one watcher tick: the edit's own
    # content must not be taken as what the server loaded, whatever its mtime says.
    import time

    from dj_spry.supervisor import ContentHashes

    f = tmp_path / "views.py"
    f.write_text("A = 1\n")
    forked = time.time()
    time.sleep(0.01)
    old = f.stat()
    f.write_text("A = 2\n")
    os.utime(f, ns=(old.st_atime_ns, int((forked - 60) * 1e9)))  # mtime from before the fork
    hashes = ContentHashes()
    hashes.remember([str(f)], forked)
    assert hashes.changed([str(f)]) == {str(f)}


def test_reloads_are_timed_from_the_save(tmp_path):
    import time

    from dj_spry.supervisor import saved_at

    f, g = tmp_path / "a.py", tmp_path / "b.py"
    f.write_text("")
    g.write_text("")
    now = time.time()
    os.utime(f, (now - 0.2, now - 0.2))
    os.utime(g, (now - 0.1, now - 0.1))
    assert saved_at([str(f), str(g)], now) == pytest.approx(now - 0.1)  # the newest save
    os.utime(g, (now - 3600, now - 3600))
    os.utime(f, (now - 3600, now - 3600))
    assert saved_at([str(f), str(g)], now) == now  # an old mtime (a copy): when noticed
    assert saved_at([str(tmp_path / "gone.py")], now) == now


def test_events_for_files_nobody_changed_are_not_saves(tmp_path):
    # macOS FSEvents reported settings.py and apps.py on a real project while their ctime
    # was hours old: no "saved unchanged" for those, and no reload.
    import time

    from dj_spry.supervisor import ContentHashes

    f = tmp_path / "settings.py"
    f.write_text("A = 1\n")
    hashes = ContentHashes()
    hashes.remember([str(f)], time.time() + 1)
    assert hashes.untouched([str(f)]) == {str(f)}
    time.sleep(0.01)
    f.write_text("A = 1\n")  # really saved, same content
    assert hashes.untouched([str(f)]) == set()
    assert hashes.changed([str(f)]) == set()
    assert hashes.untouched([str(f)]) == {str(f)}  # recorded again
    time.sleep(0.01)
    os.chmod(f, 0o600)  # metadata changes move ctime too: an event, not "nobody touched it"
    assert hashes.untouched([str(f)]) == set()
    assert hashes.untouched([str(tmp_path / "never_hashed.html")]) == set()


def test_editable_roots_come_from_direct_url_json_outside_the_project(tmp_path):
    site, proj = tmp_path / "site", tmp_path / "work" / "proj"
    proj.mkdir(parents=True)
    (tmp_path / "lib").mkdir()

    def dist(name, direct_url):
        d = site / f"{name}-1.0.dist-info"
        d.mkdir(parents=True)
        (d / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
        if direct_url is not None:
            (d / "direct_url.json").write_text(direct_url)

    def editable(path):
        return json.dumps({"url": (tmp_path / path).as_uri(), "dir_info": {"editable": True}})

    dist("sibling", editable("lib"))  # the one to watch
    dist("itself", editable("work/proj"))  # the project: watched already
    dist("parent", editable("work"))  # holds the project
    dist("gone", editable("missing"))
    dist("pinned", json.dumps({"url": (tmp_path / "lib").as_uri(), "dir_info": {}}))  # not editable
    dist("broken", "{not json")
    dist("plain", None)
    assert editable_roots(os.path.realpath(proj), path=[str(site)]) == [
        os.path.realpath(tmp_path / "lib")
    ]


def test_only_files_that_could_reload_something_are_read(tmp_path, monkeypatch):
    # A SQLite database, a log or an upload in the project is written on every request: hashing
    # one is a full read (125 ms a write for 300 MB), and it can't reload anything.
    from dj_spry import state, supervisor

    project, state_dir = tmp_path / "proj", tmp_path / "state"
    project.mkdir()
    state_dir.mkdir()
    views, db = (project / "views.py"), (project / "db.sqlite3")
    views.write_text("a\n")
    db.write_bytes(b"x" * 1000)
    views, db = os.path.realpath(views), os.path.realpath(db)
    state.write_json(str(state_dir), state.CHILD_PID, {"pid": 1, "started": 0})
    state.write_json(
        str(state_dir), state.CHILD_REPORT, {"pid": 1, "modules": [["views", views]], "watch": {}}
    )
    read = []
    monkeypatch.setattr(supervisor, "digest", lambda p: read.append(p))
    sup = supervisor.Supervisor(os.path.realpath(project), str(state_dir), [], sock=None)
    sent = []
    sup.send = sent.append
    sup.on_changes({db}, 0)
    assert read == []
    assert sent == [f'touched ["{db}"]']  # the warm server may have read it
    sup.on_changes({db, views}, 0)
    assert read == [views]
    assert sent[-1].startswith("fork ")


class FakeWatchfiles:
    """watchfiles.watch() yielding the given batches; an empty one is a timeout."""

    class DefaultFilter:
        ignore_dirs = ()

        def __init__(self, **kwargs):
            pass

    def __init__(self, batches):
        self.batches = batches

    def watch(self, *paths, **kwargs):
        yield from self.batches


def test_library_files_are_polled_on_quiet_ticks_not_before_a_reload(tmp_path, monkeypatch):
    lib = tmp_path / "lib.py"
    lib.write_text("a\n")
    views = os.path.realpath(tmp_path / "views.py")
    polls = []

    def external_files():
        polls.append(True)
        return [str(lib)]

    w = Watcher(str(tmp_path), external_files)
    w.watchfiles = FakeWatchfiles([set(), {(1, views)}, {(1, views)}, set()])
    # monotonic() per poll_due() check and per poll()
    clock = iter([0.0, 0.1, 5.0, 5.0, 5.1])
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: next(clock))
    batches = iter(w)
    assert next(batches) == set() and len(polls) == 1  # a quiet tick polls
    assert next(batches) == {views} and len(polls) == 1  # a change is handed over unpolled
    lib.write_text("bb\n")
    os.utime(lib, ns=(1, 1))
    assert next(batches) == {views} and len(polls) == 1  # handed over first...
    assert next(batches) == {str(lib)} and len(polls) == 2  # ...then polled: a second had passed
    assert next(batches) == set() and len(polls) == 3


def test_external_files_are_recomputed_only_when_a_state_file_is_rewritten(tmp_path, monkeypatch):
    project, state_dir = tmp_path / "proj", tmp_path / "state"
    project.mkdir()
    state_dir.mkdir()
    sup = Supervisor(os.path.realpath(project), str(state_dir), [], sock=None)
    sup.site_roots = (str(tmp_path / "site"),)
    lib = str(tmp_path / "site" / "lib.py")
    state.write_json(str(state_dir), state.CHILD_REPORT, {"pid": 1, "modules": [["lib", lib]]})
    computed = []
    real = sup._external_files
    monkeypatch.setattr(sup, "_external_files", lambda: computed.append(True) or real())
    assert sup.external_files() == [lib]
    assert sup.external_files() == [lib] and len(computed) == 1
    state.write_json(str(state_dir), state.CHILD_REPORT, {"pid": 2, "modules": []})
    assert sup.external_files() == [] and len(computed) == 2


def test_a_library_file_edited_after_the_server_loaded_it_counts_when_first_polled(tmp_path):
    # It joins the polled list when the server reports, up to a second before the first poll:
    # an edit in between must not become the baseline.
    import time

    old, edited = tmp_path / "old.py", tmp_path / "edited.py"
    old.write_text("a\n")
    edited.write_text("a\n")
    os.utime(old, ns=(1, 1))
    loaded = time.time() - 5
    w = Watcher(str(tmp_path), lambda: [str(old), str(edited)], loaded_at=lambda: loaded)
    assert w.poll() == {str(edited)}
    assert w.poll() == set()


def test_stopping_again_after_an_interrupted_stop_finishes_the_job(tmp_path):
    # Ctrl-C while restart_zygote() waits for the old zygote: main() stops it again
    class Zygote:
        waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt

    sup = supervisor.Supervisor(str(tmp_path), str(tmp_path), [], sock=None)
    r, sup.cmd_w = os.pipe()
    zygote = sup.zygote = Zygote()
    with pytest.raises(KeyboardInterrupt):
        sup.stop_zygote()
    sup.stop_zygote()
    assert zygote.waits == 2 and sup.zygote is None
    assert os.read(r, 100) == b"exit\n"
    os.close(r)
