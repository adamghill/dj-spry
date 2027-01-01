"""``dev --cert-file``: HTTPS from the server, and from the zygote while no server runs."""

import http.client
import re
import socket
import ssl
import subprocess
import time

import pytest
from harness import Server, copy_example, edit, get

from dj_spry import supervisor, tls


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("cert")
    cert, key = d / "cert.pem", d / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
        + ["-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost"]
        + ["-addext", "subjectAltName=IP:127.0.0.1"],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.fixture
def project(tmp_path):
    return copy_example(tmp_path / "project")


def serve(project, cert):
    extra = ["--cert-file", str(cert[0]), "--key-file", str(cert[1])]
    return Server(project, extra=extra, cafile=str(cert[0]))


def add_view(project, body):
    urls = project / "example_project" / "urls.py"
    text = urls.read_text()
    urls.write_text(
        f"{text}\nfrom django.http import HttpResponse, StreamingHttpResponse\n"
        f"def https_view(request):\n    {body}\n"
        "urlpatterns += [__import__('django.urls').urls.path('https-view', https_view)]\n"
    )


def test_requests_are_secure_and_reload(project, cert):
    add_view(
        project, "return HttpResponse(f'{request.is_secure()} {request.build_absolute_uri()}')"
    )
    with serve(project, cert) as s:
        assert s.get("/https-view") == (200, f"True https://127.0.0.1:{s.port}/https-view")
        assert f"https://127.0.0.1:{s.port}/" in s.output()
        for new in ("one", "two"):  # a cold server or a warm one
            edit(
                project / "example_project" / "urls.py",
                "return HttpResponse(",
                f"return HttpResponse('{new}' ",
            )
            s.wait_for("/https-view", lambda status, text, new=new: text.startswith(new))
        assert "Traceback" not in s.output()


def test_the_error_page_is_https_too(project, cert):
    urls = project / "example_project" / "urls.py"
    with serve(project, cert) as s:
        good = urls.read_text()
        urls.write_text(good + "\nnot valid python\n")
        _, text = s.wait_for("/", lambda status, text: status == 503)
        assert "SyntaxError" in text
        # Connections that send nothing, or only a part of the handshake, don't hold it up
        with socket.create_connection(("127.0.0.1", s.port)) as idle:
            idle.sendall(b"\x16\x03\x01")
            time.sleep(0.3)
            started = time.monotonic()
            assert s.get("/")[0] == 503
            assert time.monotonic() - started < 0.9
        urls.write_text(good)
        s.wait_for("/", lambda status, text: status == 200)


def test_an_idle_connection_does_not_hold_up_others(project, cert):
    with serve(project, cert) as s, socket.create_connection(("127.0.0.1", s.port)):
        time.sleep(0.2)
        started = time.monotonic()
        assert s.get("/")[0] == 200
        assert time.monotonic() - started < 2


def test_plain_http_gets_a_message_instead_of_a_traceback(project, cert):
    with serve(project, cert) as s:
        with pytest.raises((http.client.HTTPException, OSError)):
            get(s.port, "/")
        assert s.get("/")[0] == 200
        assert "over HTTP, but it only supports HTTPS" in s.output()
        assert "Traceback" not in s.output()


def test_a_client_that_rejects_the_certificate_gets_one_line_and_one_that_leaves_gets_none(
    project, cert
):
    with serve(project, cert) as s:
        socket.create_connection(("127.0.0.1", s.port)).close()  # browsers connect ahead
        with (
            socket.create_connection(("127.0.0.1", s.port), timeout=5) as raw,
            pytest.raises(ssl.SSLCertVerificationError),
        ):
            ssl.create_default_context().wrap_socket(raw, server_hostname="127.0.0.1")
        deadline = time.monotonic() + 5
        while "HTTPS error from 127.0.0.1: " not in s.output():
            assert time.monotonic() < deadline, s.output()
            time.sleep(0.02)
        assert s.get("/")[0] == 200
        errors = [line for line in s.output().splitlines() if "HTTPS error" in line]
        assert len(errors) == 1 and "UNKNOWN_CA" in errors[0], s.output()
        assert "Traceback" not in s.output()


def test_writing_to_a_client_that_left_prints_nothing(cert, capfd):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        client = socket.create_connection(listener.getsockname())
        conn = tls.wrap(tls.server_context(*cert), listener.accept()[0])
        client.close()
        with conn, pytest.raises(ssl.SSLEOFError) as e:
            conn.sendall(b"response")
    assert tls.handled(e.value, "127.0.0.1")
    assert capfd.readouterr().err == ""


def test_errors_that_are_not_about_tls_are_left_to_runserver(capfd):
    assert not tls.handled(ValueError("a bug"), "127.0.0.1")
    assert not tls.handled(ConnectionResetError(), "127.0.0.1")
    assert capfd.readouterr().err == ""


def test_a_response_without_a_length_ends_cleanly(project, cert):
    # Without TLS's own end-of-data message, a strict client reports a truncated response.
    add_view(project, "return StreamingHttpResponse(iter([b'a', b'b']))")
    with serve(project, cert) as s:
        context = ssl.create_default_context(cafile=str(cert[0]))
        with (
            socket.create_connection(("127.0.0.1", s.port), timeout=5) as raw,
            context.wrap_socket(
                raw, server_hostname="127.0.0.1", suppress_ragged_eofs=False
            ) as conn,
        ):
            conn.sendall(b"GET /https-view HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            data = b""
            while chunk := conn.recv(4096):
                data += chunk
        assert data.endswith(b"ab")


def test_a_certificate_that_can_not_be_used_stops_with_a_message(tmp_path, cert):
    with pytest.raises(SystemExit, match="--key-file needs --cert-file"):
        supervisor.certificate(None, "key.pem")
    with pytest.raises(SystemExit, match=re.escape(f"{tmp_path / 'no.pem'} doesn't exist")):
        supervisor.certificate(str(tmp_path / "no.pem"), None)
    with pytest.raises(SystemExit, match="can't use the certificate"):
        supervisor.certificate(str(cert[0]), None)  # the key isn't in it


def test_a_key_with_a_password_is_refused_without_asking(tmp_path, cert):
    key = tmp_path / "locked.pem"
    subprocess.run(
        ["openssl", "rsa", "-aes256", "-passout", "pass:secret", "-in", str(cert[1])]
        + ["-out", str(key)],
        check=True,
        capture_output=True,
    )
    with pytest.raises(SystemExit, match="the key has a password"):
        supervisor.certificate(str(cert[0]), str(key))


def test_paths_are_made_absolute(monkeypatch, cert):
    monkeypatch.chdir(cert[0].parent)
    assert supervisor.certificate("cert.pem", "key.pem") == (str(cert[0]), str(cert[1]))
