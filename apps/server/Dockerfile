# TODO(NT-14): verify and pin both image digests when registry access is available.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv
FROM python:3.12-slim-bookworm AS python-base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

FROM python-base AS locked
COPY --from=uv /uv /usr/local/bin/uv
ENV VIRTUAL_ENV=/app/.venv PATH="/app/.venv/bin:$PATH" UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./

FROM locked AS test
COPY app ./app
COPY alembic.ini ./
COPY tests ./tests
RUN uv sync --locked --no-editable
USER 10001:10001
RUN python -m pytest -p no:cacheprovider

FROM locked AS build
RUN uv sync --locked --no-dev --no-install-project \
    && uv pip install --no-deps uvicorn==0.38.0 click==8.3.1 h11==0.16.0

FROM python-base AS runtime
ENV PATH="/app/.venv/bin:$PATH"
COPY --from=build /app/.venv /app/.venv
COPY app ./app
COPY alembic.ini container-migrate.py ./
COPY --chmod=0555 container-entrypoint.sh /usr/local/bin/noinxtrace-entrypoint
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/noinxtrace-entrypoint"]
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
