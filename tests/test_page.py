"""The 503 page the zygote serves while no server child runs."""

from dj_spry.zygote import unavailable_response

ERROR = 'Traceback (most recent call last):\n  File "shop/views.py"\n\x1b[31;1mSyntaxError: <oops> & "bad"\x1b[0m\n'
BROWSER = b"GET / HTTP/1.1\r\nHost: x\r\nAccept: text/html,application/xhtml+xml,*/*;q=0.8\r\n\r\n"
CURL = b"GET / HTTP/1.1\r\nHost: x\r\nAccept: */*\r\n\r\n"


def split(response):
    head, body = response.split(b"\r\n\r\n", 1)
    return head.decode(), body.decode()


def test_the_same_machine_sees_the_error():
    for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        head, body = split(unavailable_response(CURL, peer, 1, ERROR))
        assert head.startswith("HTTP/1.1 503") and "text/plain" in head
        assert "SyntaxError: <oops>" in body and "shop/views.py" in body
        assert body.splitlines()[1] == 'SyntaxError: <oops> & "bad"'  # headline under the title


def test_other_machines_do_not():
    _, body = split(unavailable_response(BROWSER, "192.168.1.20", 1, ERROR))
    assert "SyntaxError" not in body and "shop/views.py" not in body
    assert "See the terminal" in body


def test_browsers_get_an_escaped_page_that_reloads_on_recovery():
    head, body = split(unavailable_response(BROWSER, "127.0.0.1", 1, ERROR))
    assert "text/html" in head and "no-store" in head
    assert "SyntaxError: &lt;oops&gt; &amp; &quot;bad&quot;" in body
    assert body.index("<b>SyntaxError: &lt;oops&gt;") < body.index("<pre>")  # headline first
    assert "<oops>" not in body
    assert "location.reload()" in body


def test_terminal_colors_are_stripped():
    _, body = split(unavailable_response(CURL, "127.0.0.1", 1, ERROR))
    assert "\x1b" not in body


def test_no_output_falls_back_to_the_terminal_hint():
    _, body = split(unavailable_response(CURL, "127.0.0.1", -9, ""))
    assert "code -9" in body and "See the terminal" in body


def test_content_length_matches():
    head, body = split(unavailable_response(BROWSER, "127.0.0.1", 1, "é" + ERROR))
    length = int(
        next(h.split(": ")[1] for h in head.split("\r\n") if h.startswith("Content-Length"))
    )
    assert length == len(body.encode())
