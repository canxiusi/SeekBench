#!/bin/bash
set -uo pipefail
mkdir -p /logs/verifier
uvx --with pytest==8.3.5 python3 --version
timeout --kill-after=5s 60s python3 -I -S -B /tests/verifier/grade.py
exit $?
