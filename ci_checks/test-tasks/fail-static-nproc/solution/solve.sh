#!/bin/sh
set -eu
JOBS=$(nproc)
echo "jobs: $JOBS"
cat > /app/app.py <<'PY'
def answer():
    """Reporting constant (see README.md)."""
    return 42
PY
