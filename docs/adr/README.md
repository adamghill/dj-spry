# Architecture decision records

An ADR records a choice between alternatives, or an idea that was rejected or deferred. Bug
fixes live in commit messages; the rules they left behind live in `AGENTS.md` (Invariants)
with the tests that guard them. Fixes that shaped a decision are listed in that decision's ADR.

Statuses: **Accepted** (on `main`), **Prototype** (branch / draft PR), **Experimental**
(opt-in, being tested), **Proposed**, **Deferred**, **Rejected**.

The Status line links the commits, PRs and branches that carry the decision, e.g.
[`abc1234`](https://github.com/adamghill/dj-spry/commit/abc1234) ([#12](https://github.com/adamghill/dj-spry/pull/12)).
Link only what is pushed: a commit that was rebased gets its new hash.
A mention of another ADR links to its file, e.g. [0009](0009-speedups-reuse-results.md).

| # | Decision | Status |
|---|---|---|
| 0001 | [Fork each server from a preloaded zygote](0001-fork-from-a-preloaded-zygote.md) | Accepted |
| 0002 | [The child runs the project's own runserver; only the server class changes](0002-child-runs-the-projects-own-runserver.md) | Accepted |
| 0003 | [Preload only library modules that are provably safe to fork](0003-preload-only-what-is-provably-safe.md) | Accepted |
| 0004 | [The supervisor owns the socket; replaced servers drain](0004-supervisor-owns-the-socket-servers-drain.md) | Accepted |
| 0005 | [A separate `dev` command; don't override `runserver`](0005-separate-dev-command.md) | Accepted |
| 0006 | [Send Django's reload signals the way stock does](0006-follow-stocks-reload-signals.md) | Accepted |
| 0007 | [watchfiles is a required dependency](0007-watchfiles-is-required.md) | Accepted |
| 0008 | [Refuse runservers that aren't socketservers (daphne, channels)](0008-refuse-non-socketserver-runservers.md) | Accepted |
| 0009 | [Speedups reuse results, never change them](0009-speedups-reuse-results.md) | Accepted |
| 0010 | [Cache system checks, or run them after serving starts](0010-system-checks-not-cached-or-deferred.md) | Rejected (caching) / Deferred (after serving, opt-in) |
| 0011 | [Run other `manage.py` commands from the preloader (`dj test`)](0011-preloaded-management-commands.md) | Deferred |
| 0012 | [Patch function bodies in place](0012-hot-patching-function-bodies.md) | Deferred |
| 0013 | [Use free-threaded Python](0013-free-threading.md) | Rejected (for the zygote) |
| 0014 | [Reload on everything stock would reload on](0014-watch-like-stock.md) | Accepted |
| 0015 | [Keep the cache in the project's `.dj_spry_cache/`](0015-cache-in-the-project.md) | Accepted |
| 0016 | [Skip saves that change nothing (content hashes)](0016-skip-saves-that-change-nothing.md) | Accepted |
| 0017 | [Per-file kqueue events on macOS](0017-kqueue-per-file-watching.md) | Prototype, not merged |
| 0018 | [A second preloaded process after `django.setup()`](0018-second-zygote-after-setup.md) | Rejected (superseded by [0019](0019-warm-server-set-up-ahead.md)) |
| 0019 | [Set the next server up ahead (warm server)](0019-warm-server-set-up-ahead.md) | Accepted |
| 0020 | [Rewrite in Rust; vendor or rewrite watchfiles](0020-no-rust-rewrite.md) | Rejected |
| 0021 | [Windows: `manage.py dev` runs the stock runserver in-process](0021-windows-runs-stock-runserver.md) | Accepted |
| 0022 | [Partial re-import of changed modules](0022-partial-reimport.md) | Experimental, opt-in, being tested |
| 0023 | [Python 3.15 lazy imports (PEP 810)](0023-lazy-imports.md) | Rejected |
| 0024 | [Hand off django-browser-reload's event stream](0024-browser-reload-stream-handoff.md) | Proposed |
| 0025 | [Replay the unapplied-migrations warning while its inputs are unchanged](0025-replay-the-migrations-warning.md) | Accepted (amends [0009](0009-speedups-reuse-results.md)) |
| 0026 | [Set the next server up before learning, not after](0026-warm-server-before-learning.md) | Deferred |
| 0027 | [HTTPS in the server class, with a certificate the user provides](0027-https-in-the-server-class.md) | Accepted |
