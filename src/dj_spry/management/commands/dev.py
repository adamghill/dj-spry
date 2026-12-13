import os
import sys

from django.core.management.base import BaseCommand

from dj_spry import interpreter_flags

# dj-spry's own options; every other argument goes to runserver untouched.
OWN_OPTIONS = {"--watch": True, "--exclude": True, "--no-preload": False}  # option -> takes a value


def split_args(args):
    """``(dj-spry options, runserver arguments)`` from what followed ``manage.py dev``."""
    own, rest = [], []
    it = iter(args)
    for arg in it:
        name = arg.split("=", 1)[0]
        if name not in OWN_OPTIONS:
            rest.append(arg)
        elif "=" in arg or not OWN_OPTIONS[name]:
            own.append(arg)
        else:
            value = next(it, None)
            if value is None:
                raise SystemExit(f"dj-spry: {name} needs a value")
            own.append(f"{name}={value}")
    return own, rest


class Command(BaseCommand):
    help = (
        "Run the development server, forking each reload from a process that already "
        "imported Django and your libraries. Takes the same arguments as runserver, plus "
        "--watch PATH (repeatable: restart when it changes; .env and .env.* always do), "
        "--exclude MODULE (never preload it) and --no-preload."
    )

    def run_from_argv(self, argv):
        # Pass runserver's arguments through untouched: the server child hands them to the
        # project's real runserver command. manage.py already applied --settings.
        project_dir = os.path.dirname(os.path.abspath(argv[0]))
        own, rest = split_args(argv[2:])
        args = [sys.executable, *interpreter_flags(), "-m", "dj_spry", "--project-dir", project_dir]
        args += ["--argv0", argv[0], *own, "--", *rest]
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, args)
