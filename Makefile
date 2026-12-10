# One-command setup and checks. Needs uv (https://docs.astral.sh/uv/); it installs the
# Python from .python-version and the locked dependencies from uv.lock into .venv.
.PHONY: setup lint test check run

setup:
	uv sync

lint:
	uv run ruff check .

# Same checks as CI's `test` job.
test:
	MPLBACKEND=Agg uv run python -m unittest discover -s tests -v

check: lint test

# Long-running service (HTTP API on :8080 plus the daily print schedule), as in the image.
run:
	uv run python -m daily_report.cli service
