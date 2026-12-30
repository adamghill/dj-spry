import os
import sys

from django.core.management import ManagementUtility
from django.core.management.base import BaseCommand

from dj_spry import interpreter_flags

# dj-spry's own options; every other argument goes to runserver untouched.
OWN_OPTIONS = {  # option -> takes a value
    "--watch": True,
    "--exclude": True,
    "--no-preload": False,
    "--cert-file": True,
    "--key-file": True,
}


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
        "--exclude MODULE (never preload it), --no-preload, and --cert-file PATH and "
        "--key-file PATH (serve HTTPS)."
    )

    def run_from_argv(self, argv):
        # Pass runserver's arguments through untouched: the server child hands them to the
        # project's real runserver command. manage.py already applied --settings.
        project_dir = os.path.dirname(os.path.abspath(argv[0]))
        own, rest = split_args(argv[2:])
        if not hasattr(os, "fork"):  # Windows
            run_stock(argv[0], own, rest)
            return
        args = [sys.executable, *interpreter_flags(), "-m", "dj_spry", "--project-dir", project_dir]
        args += ["--argv0", argv[0], *own, "--", *rest]
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, args)  # noqa: S606 - re-runs this interpreter with dj-spry's own args


def run_stock(argv0, own, rest):
    """No ``os.fork()`` (Windows): run the stock runserver in this process, reloader included.

    Not by re-launching: ``os.execv`` on Windows starts a new process and ends this one, which
    leaves the server detached from the terminal. ``sys.argv`` says ``runserver``, so the
    reloader's server process runs the stock command too.
    """
    print("dj-spry: os.fork() is not available here; running the stock runserver", file=sys.stderr)  # noqa: T201 - server output
    if own:
        print(f"dj-spry: ignoring {' '.join(own)} (dj-spry options)", file=sys.stderr)  # noqa: T201 - server output
    sys.argv = [argv0, "runserver", *rest]
    ManagementUtility(sys.argv).execute()
