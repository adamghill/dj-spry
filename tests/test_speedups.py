import json

import pytest
from django.utils.regex_helper import normalize

from dj_spry.speedups import UrlMemo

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
