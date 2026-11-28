.PHONY: up down logs test check fmt demo

up:
	docker compose up --build

down:
	docker compose down --remove-orphans

logs:
	docker compose logs -f

test:
	uv run pytest -q

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy packages apps --ignore-missing-imports
	uv run pytest -q

fmt:
	uv run ruff format apps packages

demo:
	uv run python scripts/demo.py
