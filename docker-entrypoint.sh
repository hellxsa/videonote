#!/bin/sh
set -e

# Alembic migrations land in WP-2 (backend/alembic/). Run them only when the
# directory exists, so the image builds and runs today.
if [ -d backend/alembic ]; then
    alembic upgrade head
fi

exec "$@"
