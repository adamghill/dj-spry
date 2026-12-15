# 0024. Hand off django-browser-reload's event stream

Status: Proposed · 2026-12-14

## Context
django-browser-reload's script waits 100 ms before reconnecting once the server ends its event
stream, then learns the new version and reloads. That's more than the whole 60 ms server reload
on the example project. (From reading the script; not measured in a browser.)

## Decision (proposed)
Keep the old server's stream open until the new server is ready, then send "reload" down it at
once, skipping the 100 ms wait and a reconnect. Ranked after partial re-import and before
merging kqueue.
