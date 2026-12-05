#!/bin/sh
# Single-service start (Render and similar): migrate, then serve the API and the console.
# The demo data is seeded, or its order dates refreshed, at startup when SEED_DEMO_DATA=true.
set -e
alembic upgrade head
exec uvicorn app.main:get_app --factory --host 0.0.0.0 --port "${PORT:-8000}" --no-server-header
