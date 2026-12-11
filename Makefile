# The AGENTS.md §4 verification gate as targets: one definition for the local loop and
# for CI (.github/workflows call `make lint` and `make test-live`). `ci-fast` runs
# offline; `ci-deep` adds the DB-backed tests. Tool versions come from uv.lock.
UV := uv run

lint: lint-py type imports loc
lint-py:
	$(UV) ruff check . && $(UV) ruff format --check .
type:
	$(UV) mypy src tests
imports:
	$(UV) lint-imports
loc:  # AGENTS §2: source files stay below 300 lines
	@git ls-files src | grep '\.py$$' | xargs wc -l \
	  | awk '$$1 > 300 && $$2 != "total" { print "over 300 lines: " $$0; bad = 1 } END { exit bad }'
test:
	$(UV) pytest -m "not eval" -q
test-live:  # same suite, but the DB-backed part must run: no silent skips in CI
	@test -n "$$NK_TEST_DB_DSN" || { echo "NK_TEST_DB_DSN is required (docker compose up -d postgres)" >&2; exit 2; }
	$(UV) pytest -m "not eval" -q
smoke:  # what the CI smoke job runs
	docker compose build
	docker compose up -d postgres notekeeper-mcp
smoke-down:
	docker compose down -v
run:  # the local stack from the working tree: build both images, then start every service
	docker compose up -d --build
down:  # stop it and keep the database volume (`smoke-down` deletes the volume)
	docker compose down
ci-fast: lint test
ci-deep: lint test-live

.PHONY: lint lint-py type imports loc test test-live smoke smoke-down run down ci-fast ci-deep
