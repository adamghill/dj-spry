# 0018. A second preloaded process after `django.setup()`

Status: Rejected (superseded by [0019](0019-warm-server-set-up-ahead.md)) · 2026-12-13/14

## Context
Setup (models, admin, every `ready()`) cost 110–145 ms on the generated project and ~326 ms on a
real one. The first idea: a second zygote tier holding the project after setup, forked for each
view edit and restarted on model/admin edits.

## Decision
Don't fork from a set-up process. Every app's `ready()` would have to be fork-safe (no threads,
no open DB connections); Sentry and Logfire in `ready()` already aren't. Setting up a fresh
server ahead and never forking from it ([0019](0019-warm-server-set-up-ahead.md)) gets the same saving without that constraint.
