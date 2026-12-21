PYTHON ?= python3
COMPOSE ?= docker compose

export NOINXTRACE_UID := $(shell id -u)
export NOINXTRACE_GID := $(shell id -g)

.PHONY: up down test logs clean secrets

up: secrets
	$(COMPOSE) stop dashboard api
	$(COMPOSE) up --build --detach --wait

down:
	$(COMPOSE) down

test:
	$(PYTHON) -B -m unittest discover -s scripts -p test_compose.py -v
	docker build --target test apps/server
	docker build --target test apps/web

logs:
	$(COMPOSE) logs --follow

clean:
	@printf '%s\n' 'This will permanently delete the local PostgreSQL volume and its data.'; \
	printf 'Type delete to continue: '; \
	if read -r answer && [ "$$answer" = delete ]; then $(COMPOSE) down --volumes; else exit 1; fi

secrets:
	$(PYTHON) -B scripts/compose_secrets.py
