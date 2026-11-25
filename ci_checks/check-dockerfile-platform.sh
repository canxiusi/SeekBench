#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-dockerfile-platform.sh (commit 48c413db).
# Modified for SeekBench: flat tasks/<id>/ layout; parser shared with the
# other Dockerfile checks (continuations, comments); contract of lib/common.sh.
#
# check-dockerfile-platform
#   What: no `FROM --platform=...` in environment/Dockerfile or tests/Dockerfile.
#   Why:  a hard-coded platform ties the task to one CPU architecture and forces
#         qemu emulation on the other (arm64 laptops, some runners). Note: only
#         explicit pins are caught; arch-specific downloads need a human eye.
#   Fix:  drop `--platform=`; if an artifact is arch-specific select it at build
#         time with `uname -m` / TARGETARCH. A digest pin of a multi-arch image
#         index is fine.
#   Basis: TBS check-dockerfile-platform.
# Docs: TASK_REVIEW_AUTOMATION.md#check-dockerfile-platform

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    "$PY" -B - "$CI_CHECKS_DIR/lib" "$@" <<'PYEOF'
import os, re, sys
sys.path.insert(0, sys.argv[1])
from dockerfile import instructions
failed = False
for t in sys.argv[2:]:
    for rel in ("environment/Dockerfile", "tests/Dockerfile"):
        p = os.path.join(t, rel)
        if not os.path.isfile(p):
            continue
        for n, ins, args in instructions(p):
            if ins == "FROM" and re.search(r"(^|\s)--platform(=|\s)", args):
                failed = True
                print(f"FAIL {t}: {rel}:{n}: FROM pins a platform ({args[:120]}); tasks must be architecture-portable")
sys.exit(1 if failed else 0)
PYEOF
}

ws_run check-dockerfile-platform core "$@"
