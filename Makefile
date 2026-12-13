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
# Threshold sweep (docs/evaluation.md): needs Ollama with EMBED_MODEL and VERIFIER_MODEL, no
# stores. Builds the dataset first if the QQP sample is missing (git-ignored), then the sweep,
# then eval/report/report.md and sweep.svg.
EVAL := $(UV) --group eval python
eval:
	@test -f eval/data/qqp_duplicates.jsonl || $(EVAL) eval/build_dataset.py
	$(EVAL) eval/sweep.py
	$(EVAL) eval/make_report.py
# Latency by cache status (T8.4, AT-7): 200 requests through `make dev` against real Ollama.
# API_KEY comes from the environment (scripts/create_key.py); writes eval/report/latency.json,
# then rebuilds the report so its latency section is filled (only when the bench exits 0).
bench:
	@test -n "$$API_KEY" || { echo "Set API_KEY to a tenant key (scripts/create_key.py); see eval/latency_bench.py."; exit 1; }
	$(UV) python eval/latency_bench.py
	$(EVAL) eval/make_report.py
# k6 in Docker on the host network (reaches `make dev` at 127.0.0.1:8000). Settings and the
# tenant key come from the environment, never the command line: see loadtest/steady.js.
K6_IMAGE := grafana/k6:2.4.0
K6_ENV := API_KEY BASE_URL VUS DURATION REPEAT_RATIO STREAM_RATIO THINK_S MAX_TOKENS SUMMARY_PATH ADMIN_TOKEN TENANT_ID \
	PEAK_VUS RAMP_S HOLD_S DOWN_S MAX_LATENCY_MS FAST_MS METRICS_TOKEN MEM_EVERY_S MEM_GROWTH_MB
K6 := docker run --rm --network host --user $(shell id -u):$(shell id -g) \
	-v $(CURDIR)/loadtest:/scripts -w /scripts $(foreach v,$(K6_ENV),-e $(v)) $(K6_IMAGE)

load-steady:
	@test -n "$$API_KEY" || { echo "Set API_KEY to a tenant key (scripts/create_key.py); see loadtest/steady.js."; exit 1; }
	@mkdir -p loadtest/results
	$(K6) run steady.js
# AT-6 (T9.2): ramp to 50 VUs; pass criteria in loadtest/overload.js. METRICS_TOKEN (optional)
# adds the gateway memory check.
load-overload:
	@test -n "$$API_KEY" || { echo "Set API_KEY to a tenant key (scripts/create_key.py); see loadtest/overload.js."; exit 1; }
	@mkdir -p loadtest/results
	$(K6) run overload.js
backup:
	@echo "not yet implemented (Phase 10: backups)"; exit 1
