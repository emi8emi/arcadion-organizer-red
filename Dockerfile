# The Discord bot. Build:  docker compose build     Run everything:  docker compose up -d
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app

# Dependencies first, so a code change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# The bot, its tunables and prog point files, and the schema migrations (the dashboard owns the schema; the
# migrate service runs its migrate.py with this same image, so the bot never starts on an old schema).
COPY bot ./bot
COPY config.json ./
COPY prog_points ./prog_points
COPY dashboard/server/app/migrate.py ./dashboard/server/app/migrate.py
COPY dashboard/server/app/migrations ./dashboard/server/app/migrations

ENV PATH="/opt/venv/bin:$PATH"
RUN useradd --system --no-create-home raid && mkdir -p /app/exports /app/data && chown -R raid /app
USER raid

CMD ["python", "-m", "bot"]
