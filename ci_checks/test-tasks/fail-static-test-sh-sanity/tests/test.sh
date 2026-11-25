#!/bin/bash
set -uo pipefail
mkdir -p /logs/verifier
if [ -d /tests/verifier ]; then
    echo judge-ready
timeout --kill-after=5s 60s python3 -I -S -B /tests/verifier/grade.py
exit $?
