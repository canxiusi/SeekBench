# shellcheck shell=bash
# ci/lib/gate.sh — optional host-exclusivity for CI runs on shared machines (source this file).
#
# Local entry points opt in; the execution workflow enables this for every mode.
#   CI_LOCK_DIR=/tmp/<name>.lock   enables a mkdir mutex (mkdir without -p is atomic; OWNER file inside)
#                                  and, unless CI_GATE=0, the double-zero gate below before every heavy step.
#   CI_GATE=1                      enables the gate without a lock.
# Double-zero gate: a step may start only when
#   running containers           <= CI_GATE_MAX_CONTAINERS (default 0)
#   processes with uid >= CI_GATE_UID_MIN (default 1000), excluding CI_GATE_EXCLUDE_UIDS
#                                <= CI_GATE_MAX_HIGHUID (default 0)
#   processes with uid 0         >  0   (positive control: proves `ps` sees the host's processes)
#   free disk at CI_GATE_DISK_PATH >= CI_GATE_MIN_DISK_G (default 0 = not checked)
#   MemAvailable                 >= CI_GATE_MIN_MEM_G (default 0 = not checked)
# CI_GATE_EXCLUDE_UIDS defaults to the invoking user's uid when it is not root (the CI user's own shell and
# tools would otherwise keep the gate closed forever). Processes inside containers and `docker build` are not
# visible to this gate. It waits up to CI_GATE_WAIT seconds (default 3600; poll CI_GATE_POLL=20) and then fails.
# Every evaluation is appended to CI_GATE_LOG (default: stderr) with the uid distribution.
# Lock options: CI_LOCK_WAIT (seconds, default 3600), CI_LOCK_OWNER (free text written to OWNER).

_ci_ts() { date -u +%FT%TZ; }

ci_lock_acquire() {  # ci_lock_acquire <purpose>
  [ -n "${CI_LOCK_DIR:-}" ] || return 0
  local purpose=${1:-ci} waited=0 wait_max=${CI_LOCK_WAIT:-3600}
  CI_LOCK_RID=ci-$(hostname -s 2>/dev/null)-$$-$(date +%s)
  until mkdir "$CI_LOCK_DIR" 2>/dev/null; do
    if [ $((waited % 60)) = 0 ]; then
      echo "$(_ci_ts) LOCK_WAIT $CI_LOCK_DIR held by: $(head -1 "$CI_LOCK_DIR/OWNER" 2>/dev/null || echo '<no OWNER>')" >&2
    fi
    [ "$waited" -ge "$wait_max" ] && { echo "$(_ci_ts) LOCK_TIMEOUT $CI_LOCK_DIR after ${waited}s" >&2; return 1; }
    sleep 5; waited=$((waited + 5))
  done
  printf 'owner=%s purpose=%s\nRID=%s\nPID=%s@%s\nSTART=%s\n' "${CI_LOCK_OWNER:-wsb-ci}" "$purpose" \
    "$CI_LOCK_RID" "$$" "$(hostname -s 2>/dev/null)" "$(_ci_ts)" > "$CI_LOCK_DIR/OWNER"
  CI_LOCK_HELD=1
  echo "$(_ci_ts) LOCK_ACQUIRED $CI_LOCK_DIR RID=$CI_LOCK_RID" >&2
}

ci_lock_release() {
  [ -n "${CI_LOCK_DIR:-}" ] && [ "${CI_LOCK_HELD:-0}" = 1 ] || return 0
  if grep -qx "RID=$CI_LOCK_RID" "$CI_LOCK_DIR/OWNER" 2>/dev/null; then
    rm -f "$CI_LOCK_DIR/OWNER" && rmdir "$CI_LOCK_DIR" && echo "$(_ci_ts) LOCK_RELEASED $CI_LOCK_DIR" >&2
  else
    echo "$(_ci_ts) LOCK_NOT_OURS $CI_LOCK_DIR (left untouched)" >&2
  fi
  CI_LOCK_HELD=0
}

ci_gate_enabled() {
  if [ -n "${CI_GATE:-}" ]; then [ "$CI_GATE" = 1 ]; return; fi
  [ -n "${CI_LOCK_DIR:-}" ]
}

ci_gate_once() {  # ci_gate_once <tag> [extra excluded uids...]; prints one line, returns 0 when open
  local tag=$1; shift
  local self ex uids containers c hi z da ma ok=0
  self=$(id -u)
  ex=${CI_GATE_EXCLUDE_UIDS-}
  [ -z "$ex" ] && [ "$self" != 0 ] && ex=$self
  ex="$ex $*"
  if ! docker info >/dev/null 2>&1; then echo "$(_ci_ts) GATE $tag docker_down"; return 3; fi
  # An empty successful listing means zero; a failed listing is not evidence of zero.
  if ! containers=$(docker ps -q); then echo "$(_ci_ts) GATE $tag container_probe_failed"; return 3; fi
  c=$(printf '%s\n' "$containers" | awk 'NF { n++ } END { print n + 0 }')
  if ! uids=$(ps -eo uid=); then echo "$(_ci_ts) GATE $tag process_probe_failed"; return 3; fi
  if ! printf '%s\n' "$uids" | awk 'NF != 1 || $1 !~ /^[0-9]+$/ { bad=1 } END { exit bad }'; then
    echo "$(_ci_ts) GATE $tag malformed_process_probe"; return 3
  fi
  hi=$(printf '%s\n' "$uids" | awk -v min="${CI_GATE_UID_MIN:-1000}" -v ex="$ex" '
        BEGIN { n = split(ex, a, " "); for (i = 1; i <= n; i++) skip[a[i]] = 1 }
        $1 >= min && !($1 in skip) { k++ } END { print k + 0 }')
  z=$(printf '%s\n' "$uids" | awk '$1 == 0 { k++ } END { print k + 0 }')
  da=$(df -Pk "${CI_GATE_DISK_PATH:-.}" 2>/dev/null | awk 'NR==2 { print int($4 / 1048576) }')
  ma=$(awk '/MemAvailable/ { print int($2 / 1048576) }' /proc/meminfo 2>/dev/null)
  [ "$c" -le "${CI_GATE_MAX_CONTAINERS:-0}" ] && [ "$hi" -le "${CI_GATE_MAX_HIGHUID:-0}" ] && [ "$z" -gt 0 ] \
    && [ "${da:-0}" -ge "${CI_GATE_MIN_DISK_G:-0}" ] && [ "${ma:-0}" -ge "${CI_GATE_MIN_MEM_G:-0}" ] && ok=1
  echo "$(_ci_ts) GATE $tag open=$ok running_containers=$c uid_ge${CI_GATE_UID_MIN:-1000}_excl=$hi excluded=[${ex# }] uid0_posctl=$z disk_avail_g=${da:-NA} mem_avail_g=${ma:-NA} load=$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null) uid_dist=$(printf '%s\n' "$uids" | sort -n | uniq -c | awk '{ printf "%s:%s,", $2, $1 }')"
  [ "$ok" = 1 ]
}

ci_gate() {  # ci_gate <tag> [extra excluded uids...]; no-op unless enabled
  ci_gate_enabled || return 0
  local tag=$1 waited=0 line rc
  while :; do
    line=$(ci_gate_once "$@"); rc=$?
    if [ -n "${CI_GATE_LOG:-}" ]; then echo "$line" >> "$CI_GATE_LOG"; else echo "$line" >&2; fi
    [ $rc = 0 ] && return 0
    [ "$waited" -ge "${CI_GATE_WAIT:-3600}" ] && { echo "$(_ci_ts) GATE_TIMEOUT $tag after ${waited}s" >&2; return 1; }
    sleep "${CI_GATE_POLL:-20}"; waited=$((waited + ${CI_GATE_POLL:-20}))
  done
}
