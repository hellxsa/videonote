FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

# ffmpeg is a hard pipeline dependency; curl backs the container healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

# yt-dlp EJS runtime: without it yt-dlp logs "No supported JavaScript runtime
# could be found" and some videos lose formats (WP-3 finding). The install
# script needs unzip; it is installed and purged in the same layer so the
# runtime ships without the tooling. The version check fails the build loudly
# instead of shipping a silently missing runtime.
ENV DENO_INSTALL=/usr/local
RUN apt-get update \
    && apt-get install -y --no-install-recommends unzip \
    && curl -fsSL https://deno.land/install.sh | sh \
    && deno --version \
    && apt-get purge -y unzip \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Dependency layer: re-syncs only when the lockfile changes.
# alembic.ini lives at the repo root (script_location=backend/alembic is
# relative to the workdir); the entrypoint needs it when backend/alembic exists.
COPY pyproject.toml uv.lock README.md alembic.ini ./
RUN uv sync --frozen --no-install-project

# Application code (engine + backend packages).
COPY engine/ ./engine/
COPY backend/ ./backend/
RUN uv sync --frozen

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000"]
