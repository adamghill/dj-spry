import? '../django-lib-conventions/release.justfile'

# Set up .venv with the dev group (the latest Django)
sync:
    uv sync
    uvx prek install

# Run the tests (~60-120 s: they start real servers). e.g. `just test -k warm`
test *ARGS:
    env -u PYTHONDONTWRITEBYTECODE .venv/bin/python -m pytest -q {{ ARGS }}

# The lines and branches the tests miss: test them, delete them, or leave them on purpose
coverage *ARGS:
    env -u PYTHONDONTWRITEBYTECODE .venv/bin/python -m pytest --cov=dj_spry {{ ARGS }}

# The CI matrix (python x django) locally, via nox + uv. e.g. `just matrix -s tests-3.13`
matrix *ARGS="-s tests":
    uvx nox {{ ARGS }}

# Reload latency vs stock
bench *ARGS="--rounds 10":
    env -u PYTHONDONTWRITEBYTECODE .venv/bin/python bench/reload.py {{ ARGS }}

# Lint Python
lint:
    .venv/bin/ruff check src tests bench example
    .venv/bin/ruff format --check src tests bench example

# Format Python
fmt:
    .venv/bin/ruff format src tests bench example
    .venv/bin/ruff check --fix src tests bench example

# Functions with a cyclomatic complexity over MAX: a reason to look, not to split. Never fails
complexity MAX="10":
    .venv/bin/ruff check --select C901 --config "lint.mccabe.max-complexity={{ MAX }}" --output-format concise --exit-zero src

# Type-check the package code with ty (tests are left out: Django's dynamic attributes)
type *ARGS="src":
    .venv/bin/ty check {{ ARGS }}

# Lint, type-check and test: run before you commit
check: lint type test

# Build the sdist and wheel into dist/
build:
    rm -rf dist && uv build
