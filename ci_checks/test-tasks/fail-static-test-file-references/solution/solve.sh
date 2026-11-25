#!/bin/sh
set -eu
cat > /app/app.py <<'PY'
def answer():
    """Reporting constant (see README.md)."""
    return 42
PY

printf result > /app/undocumented-report.json
