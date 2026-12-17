import os
import sys

import pytest
from django.core.management import ManagementUtility

from dj_spry.management.commands import dev
from dj_spry.management.commands.dev import split_args


def test_runserver_arguments_pass_through():
    assert split_args(["0.0.0.0:9000", "--nostatic", "--insecure"]) == (
        [],
        ["0.0.0.0:9000", "--nostatic", "--insecure"],
    )


def test_own_options_are_taken_out():
    own, rest = split_args(
        ["--watch", "../.env.shared", "8001", "--watch=conf", "--exclude", "x", "--no-preload"]
    )
    assert own == ["--watch=../.env.shared", "--watch=conf", "--exclude=x", "--no-preload"]
    assert rest == ["8001"]


def test_an_option_missing_its_value_stops_with_a_message():
    with pytest.raises(SystemExit, match="--watch needs a value"):
        split_args(["8001", "--watch"])


def test_without_fork_dev_runs_stock_runserver_in_this_process(monkeypatch, capsys):
    # Windows: no os.fork, and os.execv would detach the server from the terminal.
    monkeypatch.delattr(os, "fork")
    monkeypatch.setattr(os, "execv", lambda *a: pytest.fail("re-launched"))
    ran = []
    monkeypatch.setattr(ManagementUtility, "execute", lambda self: ran.append(self.argv))
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    dev.Command().run_from_argv(["manage.py", "dev", "8001", "--watch", "conf", "--nostatic"])
    assert ran == [["manage.py", "runserver", "8001", "--nostatic"]]
    assert sys.argv == ["manage.py", "runserver", "8001", "--nostatic"]  # what the reloader re-runs
    err = capsys.readouterr().err
    assert "running the stock runserver" in err and "ignoring --watch=conf" in err
