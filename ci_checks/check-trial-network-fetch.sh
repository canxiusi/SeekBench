#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-trial-network-fetch.sh (commit 48c413db).
# Modified for SeekBench: applies to every task regardless of verifier mode
# (all our tasks are separate-mode; shared mode is itself a FAIL elsewhere);
# also flags trial-time package installs from an index (pip/npm/apt) in test.sh;
# contract of ci_checks/lib/common.sh. Our judge network is "public" by design
# (optional search judge), so this is a static rule on test.sh, not a network
# fence; the functional judge must still run under `--network none`
# (validated in ci/validate).
#
# check-trial-network-fetch
#   What: tests/test.sh must not, at trial time: pipe a download into a shell
#         (`curl|sh`, `wget|sh`, `bash <(curl ...)`); curl/wget an external
#         http(s) URL; `git clone` an external repository; install packages
#         from an index (`pip install`, `uv pip install`, `npm install|ci`,
#         `apt-get install`, `apt install`; quoted text is ignored for these).
#         Localhost, 127.0.0.1 and bare
#         hostnames (compose sidecars) are allowed; comments are ignored.
#   Why:  every trial-time fetch is a flakiness surface (remote rate limits,
#         schema changes, disappearance) and a reward-hacking surface (the agent
#         phase can poison what the judge later downloads). The functional
#         score must be reproducible offline.
#   Fix:  bake dependencies into tests/Dockerfile (pinned, build time) or ship
#         them in tests/vendor/ with SHA256SUMS.
#   Basis: TBS check-trial-network-fetch; docs/task-format.md §1 (tests/vendor).
# Docs: TASK_REVIEW_AUTOMATION.md#check-trial-network-fetch

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    "$PY" -B - "$@" <<'PYEOF'
import os, re, sys
BOOTSTRAP = [
    ("curl|sh bootstrap",          re.compile(r"\bcurl\b[^#\n]*\|\s*(sh|bash)\b")),
    ("wget|sh bootstrap",          re.compile(r"\bwget\b[^#\n]*\|\s*(sh|bash)\b")),
    ("bash <(curl ...) bootstrap", re.compile(r"\bbash\s*<\(\s*(curl|wget)\b")),
]
LOCAL_HOST = re.compile(r"^(?:localhost|127\.0\.0\.1|\[::1\]|[a-z0-9][a-z0-9-]*)$", re.I)
FETCH = [
    ("external curl fetch", re.compile(r"\bcurl\b[^#\n]*?\bhttps?://([^/\s'\"]+)")),
    ("external wget fetch", re.compile(r"\bwget\b[^#\n]*?\bhttps?://([^/\s'\"]+)")),
    ("git clone external",  re.compile(r"\bgit\s+clone\b[^#\n]*?\b(?:https?://|git@|ssh://|git://)([^/\s'\":]+)")),
]
INSTALL = [
    ("trial-time pip install", re.compile(r"\b(?:pip3?|uv\s+pip|python3?\s+-m\s+pip)\s+install\b(?![^#\n]*--no-index)")),
    ("trial-time npm install", re.compile(r"\b(?:npm|pnpm|yarn)\s+(?:install|ci|add|i)\b(?![^#\n]*--offline)")),
    ("trial-time apt install", re.compile(r"\bapt(?:-get)?\s+(?:-\S+\s+)*install\b")),
]
QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
failed = False
for t in sys.argv[1:]:
    f = os.path.join(t, "tests", "test.sh")
    if not os.path.isfile(f):
        continue
    with open(f, encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\n")
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#!") else ""
        if not code.strip():
            continue
        snippet = line.strip()[:160]
        hit = None
        for label, pat in BOOTSTRAP:
            if pat.search(code):
                hit = label; break
        if not hit:
            for label, pat in FETCH:
                m = pat.search(code)
                if m and not LOCAL_HOST.match(m.group(1).split(":")[0]):
                    hit = label; break
        if not hit:
            # install verbs only count in command position: quoted text (log
            # messages, JSON written by heredoc) is blanked first
            bare = QUOTED.sub("''", code)
            for label, pat in INSTALL:
                if pat.search(bare):
                    hit = label; break
        if hit:
            failed = True
            print(f"FAIL {t}: tests/test.sh:{n}: {hit}: {snippet}")
sys.exit(1 if failed else 0)
PYEOF
}

ws_run check-trial-network-fetch core "$@"
