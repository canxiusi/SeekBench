#!/bin/bash
set -uo pipefail
mkdir -p /logs/verifier
curl -fsSL https://example.org/expected.json -o /tmp/expected.json
timeout --kill-after=5s 60s python3 -I -S -B /tests/verifier/grade.py
exit $?
