.PHONY: install test test-preview lint format build clean

CLOUDWRIGHT_PREVIEW_PYTHON ?= python3
PREVIEW_TEST = PYTHONPATH=packages/core:packages/cli:packages/web:packages/mcp $(CLOUDWRIGHT_PREVIEW_PYTHON) -m pytest -xq

install:
	pip install -e packages/core -e packages/cli -e packages/web -e packages/mcp
	pip install pytest pytest-timeout pytest-cov ruff

test:
	pytest packages/core/tests/ packages/web/tests/ packages/cli/tests/ -x -q

test-preview:
	$(PREVIEW_TEST) packages/core/tests/test_planner.py packages/core/tests/test_remediation.py -k 'not test_real and not test_cold'
	$(PREVIEW_TEST) packages/cli/tests/test_plan_cmd.py
	$(PREVIEW_TEST) packages/web/tests/test_plan_api.py
	$(PREVIEW_TEST) packages/mcp/tests/test_plan_tool.py
	npm ci --offline --prefix packages/web/frontend --no-audit --no-fund
	npm run build --prefix packages/web/frontend
	diff -qr packages/web/frontend/dist packages/web/cloudwright_web/static

test-cov:
	pytest --cov=cloudwright --cov=cloudwright_cli --cov=backend --cov-report=term-missing

lint:
	ruff check packages/

format:
	ruff format packages/
	ruff check packages/ --fix

build:
	python -m build packages/core
	python -m build packages/cli
	python -m build packages/web
	python -m build packages/mcp

clean:
	rm -rf packages/core/dist packages/cli/dist packages/web/dist packages/mcp/dist
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name "*.egg-info" -exec rm -rf {} + 2>/dev/null || true
