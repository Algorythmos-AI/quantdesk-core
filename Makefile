# quantdesk-core. Python repos share one venv at ../.venv (brief rule 7); CI passes VENV=.venv.
VENV ?= ../.venv
BIN := $(VENV)/bin
PY := $(BIN)/python
IMAGE ?= quantdesk-core:local

.PHONY: ci bootstrap lint format typecheck test contracts contracts-write doubles docker lock

ci: lint typecheck test contracts doubles

bootstrap:
	uv pip install --python $(PY) --require-hashes -r requirements-dev.txt

lint:
	$(BIN)/ruff check src scripts tests
	$(BIN)/ruff format --check src scripts tests

format:
	$(BIN)/ruff format src scripts tests
	$(BIN)/ruff check --fix src scripts tests

typecheck:
	$(BIN)/mypy

test:
	$(BIN)/pytest

contracts:
	$(PY) scripts/contracts_hash.py --check

contracts-write:
	$(PY) scripts/contracts_hash.py --write

doubles:
	$(PY) scripts/check_no_test_doubles.py src/quantdesk_core

docker:
	docker build -t $(IMAGE) .

lock:
	uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.12 -o requirements.txt
	uv pip compile pyproject.toml --extra dev --generate-hashes --universal --python-version 3.12 -o requirements-dev.txt
	uv pip compile pyproject.toml --extra dev --extra mutation --generate-hashes --universal --python-version 3.12 -o requirements-mutation.txt
	uv pip compile requirements-build.in --generate-hashes --universal --python-version 3.12 -o requirements-build.txt
