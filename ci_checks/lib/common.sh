# shellcheck shell=bash
# SPDX-License-Identifier: Apache-2.0
# SeekBench ci_checks shared helper (sourced by check-*.sh).
#
# Contract implemented here (Docs: TASK_REVIEW_AUTOMATION.md#contract):
#   - arguments: one or more task directories; with no arguments every
#     tasks/*/ under the repository root is checked (paths printed as tasks/<id>)
#   - output: `FAIL <task_dir>: <reason>` / `WARN <task_dir>: <reason>`, nothing
#     when a task is clean
#   - exit: 1 if any un-exempted FAIL, 0 otherwise, 2 on usage/internal error
#   - exemptions: ci_checks/exceptions/<check-name>.txt, applied by lib/exempt.py
#     (Docs: TASK_REVIEW_AUTOMATION.md#exemptions)
# Portable across bash 3.2 (macOS) and bash 5 (ubuntu): no mapfile, no
# associative arrays, no GNU-only grep/sed flags.

CI_CHECKS_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OSS_ROOT=$(cd "$CI_CHECKS_DIR/.." && pwd)
PY=${PYTHON:-python3}
export PYTHONDONTWRITEBYTECODE=1

# ws_collect_task_dirs "$@"  -> fills global array TASK_DIRS
ws_collect_task_dirs() {
    TASK_DIRS=()
    if [ $# -eq 0 ]; then
        cd "$OSS_ROOT" || exit 2
        local d
        for d in tasks/*/; do
            [ -d "$d" ] && TASK_DIRS+=("${d%/}")
        done
    else
        local a
        for a in "$@"; do
            while [ "${a%/}" != "$a" ] && [ "$a" != "/" ]; do a="${a%/}"; done
            TASK_DIRS+=("$a")
        done
    fi
}

# ws_run <check-name> <core-function> "$@"
# Runs <core-function> over the task dirs, filters through the exemption list
# and exits with the contract's status.
ws_run() {
    local check="$1" core="$2"
    shift 2
    ws_collect_task_dirs "$@"
    if [ ${#TASK_DIRS[@]} -eq 0 ]; then
        exit 0
    fi
    "$core" "${TASK_DIRS[@]}" | "$PY" -B "$CI_CHECKS_DIR/lib/exempt.py" "$check"
    local rc_core=${PIPESTATUS[0]} rc_filter=${PIPESTATUS[1]}
    if [ "$rc_core" -gt 1 ]; then
        echo "FAIL $check: internal error (core exit $rc_core)" >&2
        exit 2
    fi
    if [ "$rc_filter" -gt 1 ]; then
        exit 2
    fi
    exit "$rc_filter"
}
