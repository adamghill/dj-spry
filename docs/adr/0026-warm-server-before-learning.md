# 0026. Set the next server up before learning, not after

Status: Deferred · 2026-12-15 · relates to [0019](0019-warm-server-set-up-ahead.md)

## Context
After the first server reports what it imported, the zygote *learns*: it preloads the library
modules that server imported, then forks the warm server ([0019](0019-warm-server-set-up-ahead.md)) for the next reload. With
thread-starting libraries, learning needs one probe round per such library, and on a large
Docker-based project it took several seconds. A save during that time finds no warm server and
gets a cold one. That project's cold reloads took 1.9–3.6 s, against ~0.8 s for a warm one.

The proposed fix was to fork the warm server first and then learn. A save during learning
would then find the warm server.

## What we measured
On the example project (admin, DRF, django-ninja), the change made the **first reload after
start** slower: ~138 ms against ~55 ms. Later reloads were unchanged. The warm server forked
before learning doesn't have the modules learning preloads. `django.setup()` doesn't import the
URLconf, so those modules (224 here: ninja, pydantic, DRF) are imported after the save, in the
system checks. On a large project that cost is roughly the import time of every learned library.

Both the benefit and the cost apply only when learning has work to do, that is, when the
learned-modules cache is cold:
- the first run in a project;
- after an install or upgrade invalidates the cache (rebuilding an image with the same packages
  no longer does, since the cache is keyed on installed packages);
- after code starts importing a library not learned before.

On a second start the zygote preloads the learned modules from the cache, learning finds
nothing, and the first reload is ~50 ms with or without the change.

With a cold cache, the change speeds up a save made during learning and slows down one made
after it. A developer is more likely to save after learning finishes.

## Options considered
1. **Warm server before learning** (the proposed fix): has the trade-off above.
2. **Before learning, then replace it after learning** if learning preloaded anything and no
   reload is waiting (~10 lines in `Zygote.command`; `learn()` returns its count). Measured: the
   first reload went back to ~54 ms, and the test suite passed. The cost: while the replacement
   sets up (the "setup done ahead" time), a save gets a cold server.
3. **Option 2, keeping the old warm server until the replacement is ready.** No cold window,
   but the zygote would have to manage two warm servers in its most delicate code.
4. **Make learning itself shorter** (fewer or cheaper probe rounds). This addresses the cause,
   not the window.

## Decision
Deferred. Keep the order in [0019](0019-warm-server-set-up-ahead.md): learn, then fork the warm server. The window is a cold-cache
case only, and keying the cache on installed packages makes cold caches much rarer. None of the
options is clearly worth its cost without numbers from a project where learning is slow.

## Revisit when
On a large project, start with a cold cache (delete `.dj_spry_cache/` in the project) and read
two log lines:
- `preloaded N more library modules for the next reload (X ms)`: how long learning takes;
- `setup done ahead, Y ms` on the first reload: how long the warm server's setup takes.

If X is several seconds and Y is short, option 2 is a cheap win. If saves land in the
replacement's window in practice, consider option 3. Whichever option is chosen, check it with
a benchmark of the first edit after start on a fresh project copy: an edit made after learning
must not get slower.
