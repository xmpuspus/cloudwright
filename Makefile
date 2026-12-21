.PHONY: install test test-preview test-trusted-comment lint format build clean

PYTEST ?= pytest
PYTEST_ARGS ?= -x -q

CLOUDWRIGHT_PREVIEW_PYTHON ?= python3
PREVIEW_TEST = LITELLM_LOCAL_MODEL_COST_MAP=True PYTHON_DOTENV_DISABLED=1 \
	CLOUDWRIGHT_TF_BINARY= CLOUDWRIGHT_TF_MIRROR= CLOUDWRIGHT_TF_LOCK_FILE= \
	PYTHONPATH=packages/core:packages/cli:packages/web:packages/mcp $(CLOUDWRIGHT_PREVIEW_PYTHON) -m pytest -xq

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

test-preview:
	@version_json=$$(CHECKPOINT_DISABLE=1 terraform version -json 2>/dev/null) && \
		version=$$(printf '%s\n' "$$version_json" | $(CLOUDWRIGHT_PREVIEW_PYTHON) -c 'import json, sys; print(json.load(sys.stdin)["terraform_version"])' 2>/dev/null) && \
		test "$$version" = 1.9.8 || { printf '%s\n' 'test-preview needs Terraform 1.9.8 on PATH as terraform.' >&2; exit 1; }
	$(PREVIEW_TEST) packages/core/tests/test_planner.py packages/core/tests/test_remediation.py packages/core/tests/test_exporter_pulumi_dispatch.py -k 'not test_real_validate_passes_on_exported_spec and not test_cold_and_mirrored_initialization'
	$(PREVIEW_TEST) packages/core/tests/test_exporter.py packages/core/tests/test_hcl_escape.py -k 'aws_lookups or template_markers or fixed_notice'
	$(PREVIEW_TEST) packages/cli/tests/test_plan_cmd.py packages/cli/tests/test_drift_cmd.py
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
