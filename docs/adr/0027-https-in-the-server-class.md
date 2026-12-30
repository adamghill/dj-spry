# 0027. HTTPS in the server class, with a certificate the user provides

Status: Accepted · 2026-12-30 · [#10](https://github.com/adamghill/dj-spry/issues/10)

## Context
Stock `runserver` has no HTTPS, so projects that need it locally use django-extensions'
`runserver_plus`. It is a separate command with a Werkzeug server, which `dev` can't run
([0008](0008-refuse-non-socketserver-runservers.md)).

## Decision
- `dev --cert-file PATH [--key-file PATH]`, named like `runserver_plus`'s options. They are
  dj-spry's own, so the project's `runserver` never sees them.
- The child still runs the project's own `runserver`
  ([0002](0002-child-runs-the-projects-own-runserver.md)). Its server class wraps each accepted
  connection, sets `HTTPS=on` (wsgiref turns that into `wsgi.url_scheme`), and prints `https://`.
- The handshake runs on the first read, in the request's thread. Browsers open connections ahead
  and send nothing, so a handshake at accept would hold up every other request.
- The zygote answers its 503 over TLS too. It has one thread, so the handshake doesn't block.
- The supervisor loads the certificate before it binds, so a wrong path or key stops with a message.
  The zygote loads it once, and servers inherit it.

## Consequences
- The port only answers HTTPS. A plain HTTP request prints one line instead of a traceback.
- A new certificate needs a restart of `dev`.
- A key with a password is refused: OpenSSL would ask for it at every zygote restart.
- Nothing changes without `--cert-file`: `ssl` isn't imported by dj-spry.

## Alternatives considered
- Support `runserver_plus`: still deferred. It needs its own drain logic, and HTTPS doesn't need it.
- Create a certificate when there is none: rejected. It needs a dependency (`cryptography`), and
  browsers warn about it. `mkcert` makes one that they trust.
- A proxy in front (Caddy): works with `dev` as it is, but it is one more process to run and set up.
