#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SeekBench: regression suite for the static checks (positive / negative
# controls).
#
# Usage: ci_checks/test-tasks/run_regression.sh [--only check-a,check-b] [fixture_dir ...]
#
# For every fixture directory (default: every ci_checks/test-tasks/*/ that has
# an EXPECT file) every check (ci_checks/check-*.sh|py, discovered
# automatically) is run on that fixture alone. The set of checks that exit 1
# must equal the set listed in the fixture's EXPECT file:
#   EXPECT  one check name per line   -> that check must FAIL (exit 1)
#           `WARN <check-name>`        -> that check must print a WARN line and
#                                         must not FAIL (WARN-only checks)
#           blank lines / `# ...`      -> ignored
#   pass-static-minimal has an EXPECT with no entries: no check may FAIL.
# A check exiting with any other status (internal error) is always a mismatch.
#
# --only restricts both the checks that are run and the EXPECT entries that
# are asserted (useful while some checks are still being written).
#
# Output: a Markdown table fixture | expected | got | result, then the
# mismatching checks' output. Exit 1 on any mismatch, 0 otherwise.

HERE=$(cd "$(dirname "$0")" && pwd)
CI_CHECKS_DIR=$(cd "$HERE/.." && pwd)
PY=${PYTHON:-python3}
export PYTHONDONTWRITEBYTECODE=1

ONLY=""
FIXTURES=()
while [ $# -gt 0 ]; do
    case "$1" in
        --only) ONLY=",$2,"; shift 2 ;;
        --only=*) ONLY=",${1#--only=},"; shift ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) a="$1"; while [ "${a%/}" != "$a" ]; do a="${a%/}"; done; FIXTURES+=("$a"); shift ;;
    esac
done
if [ ${#FIXTURES[@]} -eq 0 ]; then
    for d in "$HERE"/*/; do
        d="${d%/}"
        [ -f "$d/EXPECT" ] && FIXTURES+=("$d")
    done
fi

in_only() { [ -z "$ONLY" ] && return 0; case "$ONLY" in *",$1,"*) return 0 ;; esac; return 1; }

CHECKS=()
for c in "$CI_CHECKS_DIR"/check-*.sh "$CI_CHECKS_DIR"/check-*.py; do
    [ -f "$c" ] || continue
    n=$(basename "$c"); n=${n%.sh}; n=${n%.py}
    in_only "$n" && CHECKS+=("$c")
done
if [ ${#FIXTURES[@]} -eq 0 ] || [ ${#CHECKS[@]} -eq 0 ]; then
    echo "ERROR: Regression requires at least one fixture and one check." >&2
    exit 2
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/ws-regress.XXXXXX") || exit 2
trap 'rm -rf -- "$TMP"' EXIT

sorted_csv() { LC_ALL=C sort -u | awk 'NF' | paste -sd, -; }

overall=0
ROWS=""
DETAILS=""
for fx in "${FIXTURES[@]}"; do
    fname=$(basename "$fx")
    if [ ! -f "$fx/EXPECT" ]; then
        ROWS="$ROWS| \`$fname\` | (no EXPECT) | | **MISMATCH** |
"
        overall=1
        continue
    fi
    exp_fail=$(sed -e 's/#.*//' "$fx/EXPECT" | awk 'NF==1{print $1}' | while read -r c; do in_only "$c" && echo "$c"; done | sorted_csv)
    exp_warn=$(sed -e 's/#.*//' "$fx/EXPECT" | awk 'NF==2 && $1=="WARN"{print $2}' | while read -r c; do in_only "$c" && echo "$c"; done | sorted_csv)
    got_fail=""; got_warn=""; got_err=""; bad_out=""
    for c in "${CHECKS[@]}"; do
        n=$(basename "$c"); n=${n%.sh}; n=${n%.py}
        out="$TMP/$fname.$n.out"
        case "$c" in
            *.py) "$PY" -B "$c" "$fx" >"$out" 2>&1 ;;
            *)    bash "$c" "$fx" >"$out" 2>&1 ;;
        esac
        rc=$?
        case $rc in
            0) ;;
            1) got_fail="$got_fail $n" ;;
            *) got_err="$got_err $n(exit $rc)" ;;
        esac
        grep -q '^WARN ' "$out" && got_warn="$got_warn $n"
    done
    gf=$(printf '%s\n' $got_fail | sorted_csv)
    ok=1
    [ "$gf" = "$exp_fail" ] || ok=0
    [ -z "$got_err" ] || ok=0
    missing_warn=""
    for w in $(printf '%s' "$exp_warn" | tr ',' ' '); do
        case " $got_warn " in *" $w "*) ;; *) ok=0; missing_warn="$missing_warn $w" ;; esac
    done
    got_desc="${gf:-—}"
    [ -n "$got_err" ] && got_desc="$got_desc; error:$got_err"
    [ -n "$exp_warn" ] && got_desc="$got_desc; warn: $(printf '%s\n' $got_warn | sorted_csv)"
    exp_desc="${exp_fail:-—}"
    [ -n "$exp_warn" ] && exp_desc="$exp_desc; warn: $exp_warn"
    if [ $ok -eq 1 ]; then
        result="ok"
    else
        result="**MISMATCH**"
        overall=1
        # show the output of every check whose verdict differs from EXPECT
        for c in "${CHECKS[@]}"; do
            n=$(basename "$c"); n=${n%.sh}; n=${n%.py}
            want=0; case ",$exp_fail," in *",$n,"*) want=1 ;; esac
            have=0; case " $got_fail " in *" $n "*) have=1 ;; esac
            case " $got_err " in *" $n(exit"*) have=2 ;; esac
            case " $missing_warn " in *" $n "*) have=3 ;; esac
            if [ $want -ne $have ]; then
                want_label=pass
                [ "$want" -eq 1 ] && want_label=FAIL
                case "$have" in
                    0) have_label=pass ;;
                    1) have_label=FAIL ;;
                    2) have_label=ERROR ;;
                    3) have_label='no WARN' ;;
                esac
                DETAILS="$DETAILS
### $fname / $n (expected $want_label, got $have_label)
$(cat "$TMP/$fname.$n.out")
"
            fi
        done
    fi
    ROWS="$ROWS| \`$fname\` | $exp_desc | $got_desc | $result |
"
done

echo "## SeekBench static-check regression"
echo
echo "Fixtures: ${#FIXTURES[@]} · checks: ${#CHECKS[@]}${ONLY:+ · only: ${ONLY#,}}"
echo
echo "| fixture | expected FAIL | got FAIL | result |"
echo "|---|---|---|---|"
printf '%s' "$ROWS"
if [ -n "$DETAILS" ]; then
    echo
    echo "<details><summary>Mismatches</summary>"
    echo
    echo '```'
    printf '%s\n' "$DETAILS"
    echo '```'
    echo
    echo "</details>"
fi
exit $overall
