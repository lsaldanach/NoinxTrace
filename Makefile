PYTHON ?= python3
COMPOSE ?= docker compose
ADMIN ?= local-admin
PROJECT ?= Local traces

export NOINXTRACE_UID := $(shell id -u)
export NOINXTRACE_GID := $(shell id -g)

.DEFAULT_GOAL := help

.PHONY: help up down ps admin seed demo key keys budget dataset revision eval test test-server test-replicas logs clean secrets

# Lists the targets that carry a "##" description.
help: ## List the targets
	@awk -F ':.*## ' '/^[a-z][a-z-]*:.*## / { printf "  make %-14s %s\n", $$1, $$2 }' $(firstword $(MAKEFILE_LIST))

up: secrets ## Build and start the local stack
	$(COMPOSE) stop dashboard api
	$(COMPOSE) up --build --detach --wait

down: ## Stop the stack and keep its data
	$(COMPOSE) down

ps: ## Show the state of the stack containers
	$(COMPOSE) ps -a

# Creates the first administrator at hidden password prompts. The names reach the
# shell through the environment, so their characters are never parsed as code.
admin: export NOINXTRACE_ADMIN_NAME = $(ADMIN)
admin: export NOINXTRACE_PROJECT_NAME = $(PROJECT)
admin: ## Create the first administrator (ADMIN=..., PROJECT=...)
	$(COMPOSE) run --rm -it --no-deps migrate python -m app.cli bootstrap --username "$$NOINXTRACE_ADMIN_NAME" --project-name "$$NOINXTRACE_PROJECT_NAME"

# Two synthetic projects with fixed data. Runs inside the Compose network, so it
# reaches the API by its service name. Needs the stack and an administrator.
seed: ## Load two synthetic projects
	$(COMPOSE) run --rm -it --no-deps migrate python -m app.seed --api-url http://api:8000

# One success trace and one failure trace for the first project on loopback.
demo: ## Send a success trace and a failure trace
	PYTHONPATH=packages/sdk $(PYTHON) -B examples/02_async_agent_tools.py --local-stack

# The path reaches the shell through the environment, like the administrator names.
KEY_FILE ?=
key: export NOINXTRACE_NEW_KEY_FILE = $(KEY_FILE)
key: ## Create a project ingest key (KEY_FILE=... for another file)
	$(PYTHON) -B scripts/ingest_key.py create $(if $(KEY_FILE),--output "$$NOINXTRACE_NEW_KEY_FILE")

keys: ## List ingest keys
	$(PYTHON) -B scripts/ingest_key.py list

# The IDs and names reach the shell through the environment, like the key file.
# The exit status of make hides the one of the command; see scripts/README.md.
PROJECT_ID ?=
DATASET_ID ?=
REVISION_ID ?=
BASELINE_ID ?=
NAME ?= Harbor library
CASES ?= examples/evaluation/cases.json
RUN_FILE ?= examples/evaluation/run.json
CENTS ?=
budget dataset revision eval: export NOINXTRACE_PROJECT_ID = $(PROJECT_ID)
budget: export NOINXTRACE_BUDGET_CENTS = $(CENTS)
dataset: export NOINXTRACE_DATASET_NAME = $(NAME)
revision eval: export NOINXTRACE_DATASET_ID = $(DATASET_ID)
revision: export NOINXTRACE_CASES = $(CASES)
eval: export NOINXTRACE_REVISION_ID = $(REVISION_ID)
eval: export NOINXTRACE_BASELINE_ID = $(BASELINE_ID)
eval: export NOINXTRACE_RUN_FILE = $(RUN_FILE)

budget: ## Set the job budget runs need (PROJECT_ID=..., CENTS=...)
	$(COMPOSE) run --rm -it --no-deps migrate python -m app.cli set-budget --project-id "$$NOINXTRACE_PROJECT_ID" --limit-cents "$$NOINXTRACE_BUDGET_CENTS"

dataset: ## Create a dataset (PROJECT_ID=..., NAME=...)
	$(PYTHON) -B scripts/evaluation.py create-dataset --project "$$NOINXTRACE_PROJECT_ID" --name "$$NOINXTRACE_DATASET_NAME"

revision: ## Add dataset cases (PROJECT_ID=..., DATASET_ID=..., CASES=...)
	$(PYTHON) -B scripts/evaluation.py add-revision --project "$$NOINXTRACE_PROJECT_ID" --dataset "$$NOINXTRACE_DATASET_ID" --file "$$NOINXTRACE_CASES"

eval: ## Run a regression (PROJECT_ID=..., DATASET_ID=..., REVISION_ID=...)
	$(PYTHON) -B scripts/evaluation.py run --project "$$NOINXTRACE_PROJECT_ID" --dataset "$$NOINXTRACE_DATASET_ID" --revision "$$NOINXTRACE_REVISION_ID" $(if $(BASELINE_ID),--baseline "$$NOINXTRACE_BASELINE_ID") --file "$$NOINXTRACE_RUN_FILE" --wait

test: ## Run the Compose checks and image test targets
	$(PYTHON) -B -m unittest discover -s scripts -p test_compose.py -v
	docker build --target test --build-context docs=docs apps/server
	docker build --target test apps/web

# The API and job runner suite with its own disposable PostgreSQL 16.
test-server: ## Run the server tests with a disposable database
	sh scripts/test_server.sh

# Two API processes and a runner on loopback against one disposable PostgreSQL 16.
# It does not start Docker; it needs a superuser URL for that test server.
test-replicas: ## Run the replica tests (needs a test database)
	@test -n "$$NOINXTRACE_TEST_DATABASE_URL" || { echo 'Set NOINXTRACE_TEST_DATABASE_URL' >&2; exit 1; }
	uv run --directory apps/server pytest tests/replicas

logs: ## Follow the stack logs
	$(COMPOSE) logs --follow

clean: ## Delete the database volume after confirmation
	@printf '%s\n' 'This will permanently delete the local PostgreSQL volume and its data.'; \
	printf 'Type delete to continue: '; \
	if read -r answer && [ "$$answer" = delete ]; then $(COMPOSE) down --volumes; else exit 1; fi

secrets: ## Create missing local secret files
	$(PYTHON) -B scripts/compose_secrets.py
