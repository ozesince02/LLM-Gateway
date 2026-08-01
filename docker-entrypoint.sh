#!/bin/sh
# Runs pending Alembic migrations, then hands off to uvicorn (exec, not a
# subprocess, so uvicorn becomes PID 1 and receives Docker's SIGTERM
# directly for a clean shutdown). Idempotent — `alembic upgrade head` is a
# no-op if the schema is already current, so this is safe to run on every
# container start (docs/decisions.md: Migration Execution ADR). A real
# multi-instance deployment would move this to a dedicated migration
# step/job instead of every replica racing to migrate — not needed at this
# capstone's single-instance scope.
set -e

alembic upgrade head
exec uvicorn prism.api.app:app --host 0.0.0.0 --port 8080
