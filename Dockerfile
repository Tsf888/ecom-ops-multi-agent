FROM ghcr.io/astral-sh/uv:0.12.14 AS uv
FROM python:3.11-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/opt/venv/bin:$PATH" \
    UPSTREAM_MODE=mock \
    ECOM_STATE_DIR=/app/.state \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY knowledge ./knowledge
RUN uv sync --locked --no-dev --no-editable && \
    groupadd -g 10001 ecom && useradd -r -u 10001 -g ecom ecom && \
    mkdir -p /app/.state && chown ecom:ecom /app/.state
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "ecom_ops.api:app", "--host", "0.0.0.0", "--port", "8000"]
