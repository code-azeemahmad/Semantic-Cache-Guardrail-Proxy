# Targets are named in docs/dev-environment.md section 8 (DA-8). Run from the repo root.
UV := uv run --project proxy
COMPOSE := docker compose --env-file .env -f deploy/compose.yaml
COMPOSE_OBS := $(COMPOSE) -f deploy/compose.observability.yaml

.PHONY: up down dev migrate lint typecheck test test-int test-e2e obs-up eval bench load-steady load-overload backup

up:
	@test -f .env || { echo "Missing .env: copy .env.example to .env and fill in values."; exit 1; }
	$(COMPOSE) up -d --wait
	$(COMPOSE) --profile migrate run --rm --build migrate

# --remove-orphans also stops Prometheus and Grafana without loading their file, which needs
# GRAFANA_ADMIN_PASSWORD set.
down:
	$(COMPOSE) down --remove-orphans

dev:
	$(UV) uvicorn gateway.main:app --reload --port 8000 --no-access-log --ws none

lint:
	$(UV) ruff format --check . && $(UV) ruff check .

typecheck:
	$(UV) mypy --strict proxy/src/gateway

test:
	$(UV) pytest proxy/tests/unit -q

test-int:
	$(UV) pytest proxy/tests/integration -q

test-e2e:
	$(UV) pytest -m e2e proxy/tests/e2e

# Applies migrations from WSL using DATABASE_URL in .env (postgresql+asyncpg://...@localhost:5432/...).
migrate:
	$(UV) alembic -c proxy/alembic.ini upgrade head

# Prometheus (127.0.0.1:9090) and Grafana (127.0.0.1:3000) on top of the stores; scrapes `make dev`.
obs-up:
	@test -f .env || { echo "Missing .env: copy .env.example to .env and fill in values."; exit 1; }
	$(COMPOSE_OBS) up -d --wait
eval:
	@echo "not yet implemented (Phase 8: evaluation)"; exit 1
bench:
	@echo "not yet implemented (Phase 8: evaluation)"; exit 1
load-steady:
	@echo "not yet implemented (Phase 9: load tests)"; exit 1
load-overload:
	@echo "not yet implemented (Phase 9: load tests)"; exit 1
backup:
	@echo "not yet implemented (Phase 10: backups)"; exit 1
