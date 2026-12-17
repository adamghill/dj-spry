import io
import json
import os
from pathlib import Path

import pytest
from django.utils.regex_helper import normalize

from dj_spry import speedups
from dj_spry.speedups import CACHE_DIR, MigrationCheckCache, UrlMemo, cache_path, write_json

PATTERNS = [
    r"^admin/shop/item/(?P<object_id>.+)/change/\Z",
    r"^admin/(?P<app_label>auth|shop)/\Z",
    r"^api/items/(?P<pk>[0-9]+)/(?:(?P<fmt>json|xml)/)?\Z",
    r"^static/(?P<path>.*)$",
    r"^\Z",
]


class Counting:
    def __init__(self):
        self.calls = 0

    def __call__(self, pattern):
        self.calls += 1
        return normalize(pattern)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "urls.json"


def test_url_memo_gives_what_normalize_gives(path):
    memo = UrlMemo(str(path), normalize, "6.1")
    for p in PATTERNS:
        assert memo(p) == normalize(p)
        assert memo(p) == normalize(p)  # memoized


def test_url_memo_hands_out_fresh_objects(path):
    memo = UrlMemo(str(path), normalize, "6.1")
    first = memo(PATTERNS[0])
    first[0][1].append("garbage")
    first.append(("garbage", []))
    assert memo(PATTERNS[0]) == normalize(PATTERNS[0])


def test_url_memo_is_saved_for_the_next_process(path):
    UrlMemo(str(path), normalize, "6.1")  # nothing used, nothing saved
    memo = UrlMemo(str(path), normalize, "6.1")
    for p in PATTERNS:
        memo(p)
    memo.save()
    counting = Counting()
    later = UrlMemo(str(path), counting, "6.1")
    assert [later(p) for p in PATTERNS] == [normalize(p) for p in PATTERNS]
    assert counting.calls == 0


def test_url_memo_saves_only_patterns_still_in_use(path):
    memo = UrlMemo(str(path), normalize, "6.1")
    for p in PATTERNS:
        memo(p)
    memo.save()
    later = UrlMemo(str(path), normalize, "6.1")
    later(PATTERNS[0])
    later.save()
    assert list(json.loads(path.read_text())["patterns"]) == [PATTERNS[0]]


def test_url_memo_ignores_a_file_from_another_django_version(path):
    path.write_text(json.dumps({"django": "5.2", "patterns": {PATTERNS[0]: [["wrong", []]]}}))
    assert UrlMemo(str(path), normalize, "6.1")(PATTERNS[0]) == normalize(PATTERNS[0])


def test_url_memo_survives_a_corrupt_file(path):
    path.write_text("{not json")
    assert UrlMemo(str(path), normalize, "6.1")(PATTERNS[0]) == normalize(PATTERNS[0])


def test_cache_goes_in_the_project(tmp_path):
    path = cache_path(str(tmp_path), "-urls.json")
    assert os.path.dirname(path) == str(tmp_path / CACHE_DIR)
    write_json(path, {"a": 1})
    assert json.loads(Path(path).read_text()) == {"a": 1}
    assert (tmp_path / CACHE_DIR / ".gitignore").read_text().splitlines()[-1] == "*"
    assert (tmp_path / CACHE_DIR / "CACHEDIR.TAG").exists()


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes to read-only dirs"
)
def test_cache_falls_back_to_the_home_cache_when_the_project_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "home-cache"))
    project = tmp_path / "proj"
    project.mkdir()
    project.chmod(0o555)
    try:
        path = cache_path(str(project), ".json")
        write_json(path, {"a": 1})
    finally:
        project.chmod(0o755)
    assert path.startswith(str(tmp_path / "home-cache" / "dj-spry") + os.sep)
    assert json.loads(Path(path).read_text()) == {"a": 1}
    assert not (
        tmp_path / "home-cache" / "dj-spry" / ".gitignore"
    ).exists()  # markers only in projects
    assert not (project / CACHE_DIR).exists()


def run_migration_check(project_dir, **options):
    """Django's check, as a fake that prints the warning: (output, skipped, stock calls)."""
    from django.core.management.base import BaseCommand

    out, calls = io.StringIO(), []
    cmd = BaseCommand(stdout=out, **options)

    def stock():
        calls.append(True)
        cmd.stdout.write(cmd.style.NOTICE("You have 1 unapplied migration(s)."))

    cmd.check_migrations = stock
    cache = MigrationCheckCache(project_dir)
    cache.install(cmd)
    cmd.check_migrations()
    return out.getvalue(), cache.skipped, len(calls)


def test_the_migrations_warning_is_replayed_exactly_and_never_in_other_colors(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(speedups, "migration_key", lambda: "same inputs")
    plain = run_migration_check(str(tmp_path), no_color=True)
    assert plain[1:] == (False, 1) and "unapplied" in plain[0]
    assert run_migration_check(str(tmp_path), no_color=True) == (plain[0], True, 0)
    colored = run_migration_check(str(tmp_path), force_color=True)
    assert colored[1:] == (False, 1) and colored[0] != plain[0]
    assert run_migration_check(str(tmp_path), force_color=True) == (colored[0], True, 0)


def test_a_projects_own_migration_check_always_runs(tmp_path):
    from django.core.management.base import BaseCommand

    class Command(BaseCommand):
        def check_migrations(self):
            pass

    cmd = Command()
    MigrationCheckCache(str(tmp_path)).install(cmd)
    assert "check_migrations" not in vars(cmd)
