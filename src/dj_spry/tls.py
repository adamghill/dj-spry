"""HTTPS for ``dev --cert-file``: only imported when it is used (see ADR 0027)."""

import contextlib
import ssl
import sys


class TLSSocket(ssl.SSLSocket):
    def shutdown(self, how):
        """Say that the response is complete, which clients check when it has no length.

        Doesn't wait for the client to answer: a browser may keep the connection open.
        """
        with contextlib.suppress(OSError, ValueError):  # ValueError: already shut down
            self.settimeout(0)
            self.unwrap()
        super().shutdown(how)


def no_password():
    # OpenSSL would ask for it in the terminal each time the preloader starts.
    raise ValueError("the key has a password, which dj-spry doesn't support")


def server_context(cert_file, key_file=None):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.sslsocket_class = TLSSocket
    context.load_cert_chain(cert_file, key_file, password=no_password)
    return context


def wrap(context, conn):
    """``conn`` with TLS. The handshake is left to the first read: a client that connects and
    sends nothing (browsers do) must not hold up the thread that accepts connections."""
    return context.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)


def wants_more(error):
    """The client hasn't sent the rest of the handshake, or its request, yet."""
    return isinstance(error, (ssl.SSLWantReadError, ssl.SSLWantWriteError))


def handled(error, client):
    """Print one line for a TLS error, instead of a traceback; False for any other error."""
    if not isinstance(error, ssl.SSLError):
        return False
    if error.reason == "HTTP_REQUEST":
        message = "you're accessing the server over HTTP, but it only supports HTTPS"
    elif isinstance(error, ssl.SSLEOFError):
        return True  # the client left before it sent anything: browsers connect ahead
    else:
        message = f"HTTPS error from {client}: {error.reason or error}"
    print(f"dj-spry: {message}", file=sys.stderr, flush=True)  # noqa: T201 - server output
    return True
