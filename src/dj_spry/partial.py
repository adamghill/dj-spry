"""Re-import only what changed, in a warm server (experimental: ``DJ_SPRY_PARTIAL=1``).

A warm server normally runs ``django.setup()`` ahead and is thrown away if a file it read
changed. With partial re-import it also imports the URLconf and runs the system checks
ahead, which imports the views, APIs and forms the URLconf reaches: most of a reload's
work on a big project. When the change is only to modules imported that way (after
``django.setup()``), the warm server drops those modules and every project module that
imports them, imports them again, and serves. Modules imported during setup (models,
``admin.py``, ``apps.py``, whatever ``ready()`` imports) are never re-imported: a change to
one makes the reload cold, as without this.

The warm server is used once and thrown away, so re-imports never pile up. A re-import that
raises makes the reload cold too (``state.EXIT_PARTIAL_FAILED``).
"""

import ast
import importlib
import os
import sys


def import_ahead():
    """Import the URLconf (and the urlconfs it includes) and run the system checks, as runserver
    would after the change. Their results are thrown away: the server runs them again."""
    from django.core import checks
    from django.urls import get_resolver

    get_resolver().url_patterns  # noqa: B018 - imports the root URLconf and every include()
    checks.run_checks()


def project_modules(project_dir, exclude_roots=()):
    """``{name: real path}`` of the loaded modules whose files are in the project."""
    inside = os.path.join(project_dir, "")
    out = {}
    for name, module in list(sys.modules.items()):
        f = getattr(module, "__file__", None)
        if not isinstance(f, str):
            continue
        real = os.path.realpath(f)
        if real.startswith(inside) and not any(real.startswith(r) for r in exclude_roots):
            out[name] = real
    return out


def imported_names(name, path):
    """Module names ``path`` (module ``name``) imports with import statements, anywhere in it."""
    try:
        with open(path, "rb") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return set()
    package = name if os.path.basename(path) == "__init__.py" else name.rpartition(".")[0]
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".") if package else []
                parts = parts[: len(parts) - node.level + 1]
                base = ".".join([*parts, base] if base else parts)
            out.add(base)
            out.update(f"{base}.{a.name}" for a in node.names)
    return out


def importers(modules):
    """``{name: [project modules that import it]}`` for ``modules`` (``{name: path}``)."""
    out = {}
    for name, path in modules.items():
        for dep in imported_names(name, path):
            if dep in modules and dep != name:
                out.setdefault(dep, []).append(name)
    return {k: sorted(v) for k, v in out.items()}


def urlconfs(names):
    """The modules among ``names`` that define ``urlpatterns``: re-run whenever anything is,
    since ``include("app.urls")`` keeps the patterns it was given."""
    return sorted(n for n in names if hasattr(sys.modules.get(n), "urlpatterns"))


def closure(changed, late, importers_of, always=()):
    """The modules to import again for ``changed`` files, or None if that can't be done.

    ``late``: ``{path: name}`` of project modules first imported after ``django.setup()``.
    Every changed file and every module that imports one, transitively, must be among them.
    """
    names = set()
    for path in changed:
        name = late.get(path)
        if name is None:
            return None  # a setup-time module, or not a module at all
        names.add(name)
    todo = list(names)
    while todo:
        for imp in importers_of.get(todo.pop(), ()):
            if imp not in names:
                names.add(imp)
                todo.append(imp)
    if not names <= set(late.values()):
        return None
    return sorted(names | set(always))


def reimport(names):
    """Drop ``names`` from ``sys.modules`` and import them again, URLconf first."""
    from django.conf import settings
    from django.urls import clear_url_caches

    importlib.invalidate_caches()  # a module file the finders haven't seen yet
    for name in names:
        old = sys.modules.pop(name, None)
        # ``from shop import views`` returns the package's attribute if it has one, without
        # importing: it would be the old module.
        parent, _, child = name.rpartition(".")
        if old is not None and parent in sys.modules and getattr(sys.modules[parent], child, None) is old:
            try:
                delattr(sys.modules[parent], child)
            except AttributeError:
                pass
    clear_url_caches()
    importlib.import_module(settings.ROOT_URLCONF)
    for name in names:
        if name not in sys.modules:
            importlib.import_module(name)
    clear_url_caches()
