from django.db import connections

from dj_spry import child


class FakeConnection:
    def __init__(self, usable, opened=True):
        self.connection = object() if opened else None
        self.usable, self.closed = usable, False

    def is_usable(self):
        return self.usable

    def close(self):
        self.closed = True


def test_connections_opened_ahead_are_closed_only_if_they_died(monkeypatch):
    alive, dead, never = (
        FakeConnection(True),
        FakeConnection(False),
        FakeConnection(False, opened=False),
    )
    monkeypatch.setattr(connections, "all", lambda initialized_only=False: [alive, dead, never])
    child.drop_dead_connections()
    assert (alive.closed, dead.closed, never.closed) == (False, True, False)
