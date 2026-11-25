#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-dockerfile-references.sh (commit 48c413db).
# Modified for SeekBench: parse COPY/ADD instructions instead of grepping the
# whole file (our Dockerfiles mention tests/Dockerfile in comments); cover the
# judge image too; contract of ci_checks/lib/common.sh.
#
# check-dockerfile-references
#   What: environment/Dockerfile (agent image) must not COPY/ADD anything whose
#         source path names solution/, tests/, verifier/, solve.sh, test.sh or
#         test_*.py, or escapes the build context (`..`, absolute source path);
#         tests/Dockerfile (judge image) must not COPY/ADD solution/ or solve.sh,
#         or escape its context. `COPY --from=<stage>` is not inspected.
#   Why:  the agent image must not ship the reference solution or the judge;
#         the judge image must not ship the reference solution as an input the
#         candidate could be swapped with.
#   Fix:  keep judge files under tests/ (judge build context) and the reference
#         solution under solution/ (applied by the oracle agent only).
#   Basis: docs/task-format.md §1 (build contexts environment/ and tests/).
# Docs: TASK_REVIEW_AUTOMATION.md#check-dockerfile-references

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    "$PY" -B - "$CI_CHECKS_DIR/lib" "$@" <<'PYEOF'
import fnmatch, os, sys
sys.path.insert(0, sys.argv[1])
from dockerfile import instructions, copy_sources
failed = False

def bad_agent(src):
    p = src.replace("\\", "/")
    if "://" in p:
        return None  # remote ADD: a download, not a task-file reference
    if p.startswith("/"):
        return "absolute source path"
    comps = [c for c in p.split("/") if c not in ("", ".")]
    if ".." in comps:
        return "source escapes the build context"
    for c in comps:
        if c in ("solution", "tests", "verifier"):
            return f"path component '{c}/'"
    base = comps[-1] if comps else p
    if base in ("solve.sh", "test.sh") or fnmatch.fnmatch(base, "test_*.py"):
        return f"file '{base}'"
    return None

def bad_judge(src):
    p = src.replace("\\", "/")
    comps = [c for c in p.split("/") if c not in ("", ".")]
    if ".." in comps:
        return "source escapes the build context"
    if "solution" in comps:
        return "path component 'solution/'"
    if comps and comps[-1] == "solve.sh":
        return "file 'solve.sh'"
    return None

for t in sys.argv[2:]:
    for rel, judge in (("environment/Dockerfile", bad_agent), ("tests/Dockerfile", bad_judge)):
        p = os.path.join(t, rel)
        if not os.path.isfile(p):
            continue
        for n, ins, args in instructions(p):
            if ins not in ("COPY", "ADD"):
                continue
            srcs, dest, flags = copy_sources(args)
            if any(f.startswith("--from") for f in flags):
                continue
            for s in srcs:
                why = judge(s)
                if why:
                    failed = True
                    kind = "agent image" if rel.startswith("environment") else "judge image"
                    print(f"FAIL {t}: {rel}:{n}: {ins} source '{s}' ({why}) must not go into the {kind}")
sys.exit(1 if failed else 0)
PYEOF
}

ws_run check-dockerfile-references core "$@"
