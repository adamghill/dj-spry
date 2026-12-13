import pytest

from dj_spry.management.commands.dev import split_args


def test_runserver_arguments_pass_through():
    assert split_args(["0.0.0.0:9000", "--nostatic", "--insecure"]) == (
        [],
        ["0.0.0.0:9000", "--nostatic", "--insecure"],
    )


def test_own_options_are_taken_out():
    own, rest = split_args(["--watch", "../.env.shared", "8001", "--watch=conf", "--exclude", "x", "--no-preload"])
    assert own == ["--watch=../.env.shared", "--watch=conf", "--exclude=x", "--no-preload"]
    assert rest == ["8001"]


def test_an_option_missing_its_value_stops_with_a_message():
    with pytest.raises(SystemExit, match="--watch needs a value"):
        split_args(["8001", "--watch"])
