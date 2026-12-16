# ORCA AI — developer tasks. All targets are local-only; nothing here touches Google Cloud.
SHELL := /bin/bash
.DEFAULT_GOAL := help

PY        ?= python3.13
VENV      ?= .venv
BIN       := $(VENV)/bin
PORT      ?= 8080
IMAGE     ?= orca-ai:dev
AI_EXTRAS ?= openai
TERRAFORM ?= terraform
TF_ENVS   := infrastructure/terraform/envs/staging infrastructure/terraform/envs/production
TEST_DATABASE_URL ?= postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test

LOCAL_ENV := ORCA_ENVIRONMENT=local ORCA_MODE=MOCK ORCA_AI_PROVIDER=mock \
             ORCA_AI_PROVIDER_ALLOWLIST=mock ORCA_DELIVERY_ENABLED=false ORCA_LOG_JSON=false

.PHONY: help install lint format typecheck test test-unit test-integration test-acceptance \
        db-start db-stop migrate-local run-local docker-build compose-up compose-down \
        tf-fmt tf-validate

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

$(BIN)/python:
	$(PY) -m venv $(VENV)

install: $(BIN)/python ## Create venv and install app + dev + all AI SDK extras
	$(BIN)/pip install -e ".[dev,all-providers]"

lint: ## ruff check (CI parity)
	$(BIN)/ruff check .

format: ## ruff format + autofix
	$(BIN)/ruff format .
	$(BIN)/ruff check --fix .

typecheck: ## mypy --strict on app/
	$(BIN)/mypy app

test: ## All tests (needs local Postgres for integration tests)
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) $(BIN)/pytest

test-unit: ## Unit tests (no network, no DB)
	$(BIN)/pytest tests/unit

test-integration: ## Integration tests against local Postgres
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) $(BIN)/pytest tests/integration

test-acceptance: ## Acceptance tests (HTTP-level simulated Google Workspace; PILOT/PREVIEW/READ_ONLY + real adapters)
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) $(BIN)/pytest tests/acceptance

db-start: ## Start isolated local Postgres on 127.0.0.1:55432
	./scripts/local_db.sh start
	./scripts/local_db.sh createdb orca_ai orca_test

db-stop: ## Stop local Postgres
	./scripts/local_db.sh stop

migrate-local: db-start ## alembic upgrade head against the LOCAL database only
	$(LOCAL_ENV) ORCA_DATABASE_URL=$$(./scripts/local_db.sh url orca_ai) $(BIN)/alembic upgrade head

run-local: migrate-local ## uvicorn --reload in MOCK mode on 127.0.0.1:$(PORT)
	$(LOCAL_ENV) ORCA_DATABASE_URL=$$(./scripts/local_db.sh url orca_ai) \
	  $(BIN)/uvicorn --factory app.main:create_app --host 127.0.0.1 --port $(PORT) --reload --reload-dir app

docker-build: ## Build the container image locally (never pushes)
	docker build --build-arg AI_EXTRAS=$(AI_EXTRAS) -t $(IMAGE) .

compose-up: ## docker compose stack (postgres:16 on :5433, migrate, app in MOCK)
	docker compose up --build

compose-down: ## Stop compose stack and delete its local volume
	docker compose down --volumes

tf-fmt: ## terraform fmt (rewrite)
	$(TERRAFORM) fmt -recursive infrastructure/terraform

tf-validate: ## terraform fmt -check + init -backend=false + validate (no cloud access)
	$(TERRAFORM) fmt -check -recursive infrastructure/terraform
	@for d in $(TF_ENVS); do \
	  echo "== $$d"; \
	  $(TERRAFORM) -chdir=$$d init -backend=false -input=false >/dev/null && \
	  $(TERRAFORM) -chdir=$$d validate || exit 1; \
	done
