from pathlib import Path

from django.apps import AppConfig
from django.utils.autoreload import autoreload_started


def watch_extra_file(sender, **kwargs):
    # A file no file_changed receiver handles: editing it restarts the server, as in stock.
    sender.extra_files.add(Path(__file__).resolve().parent.parent / "watched.txt")


class ShopConfig(AppConfig):
    name = "shop"

    def ready(self):
        autoreload_started.connect(watch_extra_file)
