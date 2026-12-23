PYTHON ?= python3
COMPOSE ?= docker compose

export NOINXTRACE_UID := $(shell id -u)
export NOINXTRACE_GID := $(shell id -g)

.PHONY: up down seed demo key keys test test-replicas logs clean secrets

up: secrets
	$(COMPOSE) stop dashboard api
	$(COMPOSE) up --build --detach --wait

down:
	$(COMPOSE) down

# Two synthetic projects with fixed data. Runs inside the Compose network, so it
# reaches the API by its service name. Needs the stack and an administrator.
seed:
	$(COMPOSE) run --rm -it --no-deps migrate python -m app.seed --api-url http://api:8000

# One success trace and one failure trace for the first project on loopback.
demo:
	PYTHONPATH=packages/sdk $(PYTHON) -B examples/02_async_agent_tools.py --local-stack

key:
	$(PYTHON) -B scripts/ingest_key.py create

keys:
	$(PYTHON) -B scripts/ingest_key.py list

test:
	$(PYTHON) -B -m unittest discover -s scripts -p test_compose.py -v
	docker build --target test --build-context docs=docs apps/server
	docker build --target test apps/web

# Two API processes and a runner on loopback against one disposable PostgreSQL 16.
# It does not start Docker; it needs a superuser URL for that test server.
test-replicas:
	@test -n "$$NOINXTRACE_TEST_DATABASE_URL" || { echo 'Set NOINXTRACE_TEST_DATABASE_URL' >&2; exit 1; }
	uv run --directory apps/server pytest tests/replicas

logs:
	$(COMPOSE) logs --follow

clean:
	@printf '%s\n' 'This will permanently delete the local PostgreSQL volume and its data.'; \
	printf 'Type delete to continue: '; \
	if read -r answer && [ "$$answer" = delete ]; then $(COMPOSE) down --volumes; else exit 1; fi

secrets:
	$(PYTHON) -B scripts/compose_secrets.py
