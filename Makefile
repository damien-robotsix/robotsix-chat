.PHONY: install test lint lint-md format fmt-md format-check typecheck spellcheck check-sse-types check-subsession-kinds check-subsession-statuses check-activity-kinds check-image-mime-sync clean all

SOURCES = src/robotsix_chat tests

install:
	uv sync --all-extras

test:
	uv run pytest --cov --cov-report=term-missing

lint:
	uv run ruff check $(SOURCES)

lint-md:          ## Lint Markdown files (structural)
	uv run pre-commit run markdownlint-cli2 --all-files

fmt-md:           ## Format Markdown files (whitespace/wrapping)
	uv run pre-commit run mdformat --all-files

format:
	uv run ruff check --fix $(SOURCES)
	uv run ruff format $(SOURCES)

format-check:
	uv run ruff format --check $(SOURCES)
	uv run ruff check $(SOURCES)

typecheck:
	uv run mypy $(SOURCES)

check-sse-types:
	python scripts/check_sse_event_types.py

check-subsession-kinds:
	python scripts/check_subsession_kinds.py

check-subsession-statuses:
	python scripts/check_subsession_statuses.py

check-activity-kinds:
	python scripts/check_activity_kinds.py

check-image-mime-sync:
	python scripts/check_image_mime_sync.py

spellcheck:          ## Run spell-checking (typos)
	uv run pre-commit run typos --all-files

clean:
	rm -rf .coverage .mypy_cache .ruff_cache .pytest_cache
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

all: lint format-check typecheck test
