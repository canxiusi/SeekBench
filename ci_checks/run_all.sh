#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SeekBench: run every static check over a set of task directories.
#
# Usage: ci_checks/run_all.sh [task_dir ...]
#   With no arguments every tasks/*/ under the repository root is checked.
#   Checks are discovered automatically: every ci_checks/check-*.sh (run with
#   bash) and ci_checks/check-*.py (run with python3 -B); nothing is
#   hard-coded here. Each check gets all task directories in one call.
#
# Output (stdout, Markdown, suitable for $GITHUB_STEP_SUMMARY):
#   a table  check | result | FAIL | WARN | exempt  followed by the raw
#   FAIL/WARN lines of every check in a collapsible block.
#   result: pass / FAIL (exit 1) / ERROR (any other non-zero exit).
# Exit status: 1 if any check exits non-zero, else 0.
#
# Environment: PYTHON (default python3, needs >= 3.11 for tomllib).
# Docs: TASK_REVIEW_AUTOMATION.md

CI_CHECKS_DIR=$(cd "$(dirname "$0")" && pwd)
OSS_ROOT=$(cd "$CI_CHECKS_DIR/.." && pwd)
PY=${PYTHON:-python3}
export PYTHONDONTWRITEBYTECODE=1

TASK_DIRS=()
if [ $# -eq 0 ]; then
    cd "$OSS_ROOT" || exit 2
    for d in tasks/*/; do
        [ -d "$d" ] && TASK_DIRS+=("${d%/}")
    done
else
    for a in "$@"; do
        while [ "${a%/}" != "$a" ] && [ "$a" != "/" ]; do a="${a%/}"; done
        TASK_DIRS+=("$a")
    done
fi

if [ ${#TASK_DIRS[@]} -eq 0 ]; then
    echo "ERROR: No task directories to check; install the pinned dataset before a full sweep." >&2
    exit 2
fi

CHECKS=()
for c in "$CI_CHECKS_DIR"/check-*.sh "$CI_CHECKS_DIR"/check-*.py; do
    [ -f "$c" ] && CHECKS+=("$c")
done
if [ ${#CHECKS[@]} -eq 0 ]; then
    echo "ERROR: No check scripts were found." >&2
    exit 2
fi
# stable order independent of glob/extension grouping
SORTED=$(for c in "${CHECKS[@]}"; do printf '%s\n' "$c"; done | LC_ALL=C sort)
CHECKS=()
while IFS= read -r c; do [ -n "$c" ] && CHECKS+=("$c"); done <<EOF_SORTED
$SORTED
EOF_SORTED

TMP=$(mktemp -d "${TMPDIR:-/tmp}/ws-run-all.XXXXXX") || exit 2
trap 'rm -rf -- "$TMP"' EXIT

overall=0
ROWS=""
for c in "${CHECKS[@]}"; do
    name=$(basename "$c"); name=${name%.sh}; name=${name%.py}
    out="$TMP/$name.out"
    case "$c" in
        *.py) "$PY" -B "$c" "${TASK_DIRS[@]}" >"$out" 2>"$TMP/$name.err" ;;
        *)    bash "$c" "${TASK_DIRS[@]}" >"$out" 2>"$TMP/$name.err" ;;
    esac
    rc=$?
    nfail=$(grep -c '^FAIL ' "$out")
    nexempt=$(grep -c '^WARN [^:]*: \[exempt\]' "$out")
    nwarn=$(grep -c '^WARN ' "$out")
    nwarn=$((nwarn - nexempt))
    case $rc in
        0) result="pass" ;;
        1) result="**FAIL**"; overall=1 ;;
        *) result="**ERROR** (exit $rc)"; overall=1 ;;
    esac
    ROWS="$ROWS| \`$name\` | $result | $nfail | $nwarn | $nexempt |
"
done

echo "## SeekBench static checks"
echo
echo "Tasks checked: ${#TASK_DIRS[@]} · checks: ${#CHECKS[@]}"
echo
echo "| check | result | FAIL | WARN | exempt |"
echo "|---|---|---:|---:|---:|"
printf '%s' "$ROWS"
echo
echo "<details><summary>Details (FAIL / WARN lines)</summary>"
echo
echo '```'
for c in "${CHECKS[@]}"; do
    name=$(basename "$c"); name=${name%.sh}; name=${name%.py}
    if [ -s "$TMP/$name.out" ] || [ -s "$TMP/$name.err" ]; then
        echo "### $name"
        cat "$TMP/$name.out"
        [ -s "$TMP/$name.err" ] && sed 's/^/stderr: /' "$TMP/$name.err"
    fi
done
echo '```'
echo
echo "</details>"
exit $overall
