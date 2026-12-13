import os
import sys

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Run the development server, forking each reload from a process that already "
        "imported Django and your libraries. Takes the same arguments as runserver."
    )

    def run_from_argv(self, argv):
        # Pass the arguments through untouched: the server child hands them to the
        # project's real runserver command. manage.py already applied --settings.
        project_dir = os.path.dirname(os.path.abspath(argv[0]))
        args = [sys.executable, "-m", "dj_dev", "--project-dir", project_dir, "--argv0", argv[0], "--", *argv[2:]]
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, args)
