"""dj-spry: a Django development server that reloads from a pre-warmed process."""

import sys

__version__ = "0.1.0"


def interpreter_flags():
    """This interpreter's flags, for a Python process dj-spry starts, as stock's reloader
    passes them on: ``-u`` (unbuffered output: a print() in a view reaches a pipe at once),
    ``-W`` and ``-X`` options."""
    out = sys.__stdout__
    flags = ["-u"] if out is not None and getattr(out, "write_through", False) else []  # how -u shows
    flags += [f"-W{o}" for o in sys.warnoptions]
    flags += [f"-X{k}" if v is True else f"-X{k}={v}" for k, v in sys._xoptions.items()]
    return flags
