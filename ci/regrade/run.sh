#!/usr/bin/env bash
# run.sh SOURCE_JOB SEALED_PROVENANCE CURRENT_TASK NEW_OUTPUT
# Linux only; trusted local inputs, no model calls. Requires CI_LOCK_DIR and gate.
set -e -o pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
. "$HERE/../lib/gate.sh"
[ "$#" = 4 ] || { echo 'Usage: run.sh SOURCE_JOB SEALED_PROVENANCE CURRENT_TASK NEW_OUTPUT' >&2; exit 2; }
[ "$(uname -s)" = Linux ] || { echo 'Regrade execution requires Linux.' >&2; exit 2; }
[ -n "${CI_LOCK_DIR:-}" ] && ci_gate_enabled || { echo 'Set CI_LOCK_DIR and enable the double-zero gate.' >&2; exit 2; }
PY=${CI_PYTHON:-python3}
HARBOR=${HARBOR:-harbor}
SOURCE=$(cd "$1" && pwd -P)
PROVENANCE=$(realpath "$2")
TASK=$(cd "$3" && pwd -P)
# A fresh, disjoint output is mandatory: never alter the historical input.
"$PY" -B - "$SOURCE" "$PROVENANCE" "$TASK" "$4" <<'PY_PATH'
from pathlib import Path
import sys
output = Path(sys.argv[4]).resolve()
for arg in sys.argv[1:4]:
    source = Path(arg).resolve()
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise SystemExit("Output must be disjoint from source, provenance and task")
PY_PATH
mkdir "$4"
OUT=$(cd "$4" && pwd -P)
# Guard runs before any Docker command, lock or source copying.
"$PY" -B "$HERE/regrade.py" guard "$SOURCE" "$PROVENANCE" "$TASK" "$OUT/guard.json"
ci_lock_acquire historical-regrade || exit 1
cleanup() {
  local rc=$?
  trap - EXIT
  set +e
  # Ownership comes from Docker's exact compose working-directory label.
  # Never delete by task name: a previous run may have used the same task.
  "$PY" -B - "$OUT/task" <<'PY_CLEAN'
import json, pathlib, subprocess, sys
root = pathlib.Path(sys.argv[1]).resolve()
def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()
ids = docker("ps", "-aq").split()
projects = set()
for cid in ids:
    info = json.loads(docker("inspect", cid))[0]
    labels = info.get("Config", {}).get("Labels") or {}
    work = labels.get("com.docker.compose.project.working_dir")
    if work and pathlib.Path(work).resolve().is_relative_to(root):
        projects.add(labels["com.docker.compose.project"])
        subprocess.run(["docker", "rm", "-f", cid], check=True, stdout=subprocess.DEVNULL)
for project in projects:
    for nid in docker("network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}").split():
        subprocess.run(["docker", "network", "rm", nid], check=True, stdout=subprocess.DEVNULL)
PY_CLEAN
  [ "$?" = 0 ] || rc=1
  ci_gate after-regrade || rc=1
  ci_lock_release
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
export CI_GATE_LOG="$OUT/gate.txt" CI_GATE_DISK_PATH="$OUT"
ci_gate before-regrade
mkdir "$OUT/task"
cp -a "$TASK" "$OUT/task/"
CURRENT="$OUT/task/$(basename "$TASK")"
"$PY" -B "$HERE/regrade.py" guard "$SOURCE" "$PROVENANCE" "$CURRENT" "$OUT/copied-task-guard.json"
# Preserve the original historical source; Harbor receives a disposable copy.
cp -a "$SOURCE" "$OUT/source"
UNSETS=(-u ENABLE_SEARCH_JUDGE)
while IFS='=' read -r name value; do
  case "$name" in JUDGE_*|OPENAI_API_KEY|ANTHROPIC_API_KEY|TAVILY_API_KEY) UNSETS+=(-u "$name");; esac
done < <(env)
rc=0
env "${UNSETS[@]}" timeout --signal=TERM --kill-after=30 "${CI_HARBOR_TIMEOUT:-7200}" \
  "$HARBOR" jobs regrade "$OUT/source" -p "$CURRENT" -e docker -n 1 \
  --job-name regrade --jobs-dir "$OUT/jobs" \
  --ve ENABLE_SEARCH_JUDGE=0 --ve JUDGE_API_KEY= --ve JUDGE_MODEL= --ve JUDGE_BASE_URL= \
  > "$OUT/harbor.log" 2>&1 < /dev/null || rc=$?
"$PY" -B "$HERE/regrade.py" guard "$SOURCE" "$PROVENANCE" "$CURRENT" "$OUT/final-guard.json"
"$PY" -B "$HERE/regrade.py" report "$SOURCE" "$OUT/jobs/regrade" "$OUT/report.json" --harbor-rc "$rc"
cat "$OUT/report.md"
