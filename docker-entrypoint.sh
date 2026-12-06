#!/bin/sh
set -e

storage="${STORAGE_PATH:-/app/storage}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$storage"
    find "$storage" ! -user app -exec chown app:app {} +
    exec gosu app "$0" "$@"
fi

# Preserve the failed deployment and expose enough revision information in logs
# for operators whose hosting console has no terminal access.
if ! alembic upgrade head; then
    printf '%s\n' '[migration diagnostics] Available revision heads and source files:'
    alembic heads --verbose || true
    printf '%s\n' '[migration diagnostics] Current database revision(s):'
    # Avoid --verbose here: it also displays database connection information.
    alembic current || true
    exit 1
fi
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
