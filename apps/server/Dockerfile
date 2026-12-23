# Multi-architecture index digests. Dependabot proposes updates.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS python-base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

FROM python-base AS locked
COPY --from=uv /uv /usr/local/bin/uv
ENV VIRTUAL_ENV=/app/.venv PATH="/app/.venv/bin:$PATH" UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./

FROM locked AS test
# Tests read the contracts and docs relative to the repository root, so this
# stage mirrors that layout. `make test` passes the `docs` build context.
WORKDIR /repo/apps/server
ENV VIRTUAL_ENV=/repo/apps/server/.venv PATH="/repo/apps/server/.venv/bin:$PATH"
COPY pyproject.toml uv.lock README.md ./
COPY app ./app
COPY alembic.ini ./
COPY tests ./tests
COPY --from=docs . /repo/docs
RUN uv sync --locked --no-editable
USER 10001:10001
RUN python -m pytest -p no:cacheprovider

FROM locked AS build
RUN uv sync --locked --no-dev --group serve --no-install-project

FROM python-base AS runtime
ENV PATH="/app/.venv/bin:$PATH"
COPY --from=build /app/.venv /app/.venv
COPY app ./app
COPY alembic.ini container-migrate.py ./
COPY --chmod=0555 container-entrypoint.sh /usr/local/bin/noinxtrace-entrypoint
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/noinxtrace-entrypoint"]
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
