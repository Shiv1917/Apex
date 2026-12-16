FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"

# Dependencies first: this layer only changes when the lock file does.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --no-cache
COPY config ./config
COPY migrations ./migrations

# The named volumes take over this ownership when they are first created.
RUN useradd --uid 10001 apex && mkdir -p data traces reports && chown apex data traces reports
USER apex
EXPOSE 8000
CMD ["apex", "serve", "--host", "0.0.0.0"]
