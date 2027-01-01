# A shared lock keeps development and the three service images in sync.
FROM python:3.13.17-slim AS deps
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --only-group copilot --no-install-project

FROM python:3.13.17-slim
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=deps /opt/venv /opt/venv
WORKDIR /srv
COPY services/ops-copilot/copilot ./copilot
RUN useradd -r -u 10001 app && mkdir -p /data && chown app /data
USER app
EXPOSE 8001
CMD ["uvicorn", "copilot.main:app", "--host", "0.0.0.0", "--port", "8001", "--no-access-log"]
