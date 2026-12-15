# Set up .venv with the dev group (the latest Django)
sync:
    uv venv --allow-existing
    uv pip install -e . --group dev

# Run the tests (~60-120 s: they start real servers). e.g. `just test -k warm`
test *ARGS:
    env -u PYTHONDONTWRITEBYTECODE .venv/bin/python -m pytest -q {{ ARGS }}

# The CI matrix (python x django) locally, via nox + uv. e.g. `just matrix -s tests-3.13`
matrix *ARGS="-s tests":
    uvx nox {{ ARGS }}

# Reload latency vs stock
bench *ARGS="--rounds 10":
    env -u PYTHONDONTWRITEBYTECODE .venv/bin/python bench/reload.py {{ ARGS }}

# Lint Python
lint:
    uvx ruff check src tests bench example
    uvx ruff format --check src tests bench example

# Format Python
fmt:
    uvx ruff format src tests bench example
    uvx ruff check --fix src tests bench example

# Build the sdist and wheel into dist/
build:
    rm -rf dist && uv build
