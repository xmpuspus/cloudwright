.PHONY: install test test-trusted-comment lint format build clean

PYTEST ?= pytest
PYTEST_ARGS ?= -x -q

install:
	pip install -e packages/core -e packages/cli -e packages/web -e packages/mcp
	pip install pytest pytest-timeout pytest-cov pytest-asyncio ruff

test:
	$(PYTEST) packages/core/tests/ $(PYTEST_ARGS)
	$(PYTEST) packages/web/tests/ $(PYTEST_ARGS)
	$(PYTEST) packages/cli/tests/ $(PYTEST_ARGS)
	$(PYTEST) packages/mcp/tests/ $(PYTEST_ARGS)

test-trusted-comment:
	$(PYTEST) .github/actions/cloudwright-pr-comment/tests/test_trusted_publisher.py .github/actions/cloudwright-pr-comment/tests/test_render_comment.py $(PYTEST_ARGS)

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
