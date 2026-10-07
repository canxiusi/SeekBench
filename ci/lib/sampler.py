#!/usr/bin/env python3
"""Host process / container sampler with an optional safety watchdog, for runs that may start many processes.

Usage: sampler.py OUTDIR NAME_PREFIX STOPFILE [--interval 0.5] [--watch-uid U ...] [--emergency]
  Samples every --interval seconds until STOPFILE exists. Writes OUTDIR/sampler.tsv (one row per sample),
  OUTDIR/sampler-events.txt (docker inspect of matched containers, errors) and OUTDIR/sampler-peak.json.
  Containers are matched by name prefix NAME_PREFIX. Per-container pids/memory come from the container's cgroup,
  located automatically: cgroup v2 + systemd driver (system.slice/docker-<id>.scope), cgroup v2 + cgroupfs
  driver (docker/<id>), or cgroup v1 (pids/docker/<id>, memory/docker/<id>). If none is found the columns are -1.
  Process counts by uid: --watch-uid values are counted individually (default 65534); uids >= 100000 are
  counted as "high" (random per-run candidate uids); other uids >= 1000 as "other".
  --emergency: when MemAvailable < 1200 MB or total processes > 30000, `docker rm -f` the matched containers
  that were created after the sampler started (never containers that existed before it). Off by default.
"""
import argparse
import json
import os
import subprocess
import time
from datetime import datetime, timezone

CG = "/sys/fs/cgroup"


def ts():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def cg_paths(cid):
    """Return (pids_current_path, memory_path) for a container id, or (None, None)."""
    cands = [
        (f"{CG}/system.slice/docker-{cid}.scope/pids.current", f"{CG}/system.slice/docker-{cid}.scope/memory.current"),
        (f"{CG}/docker/{cid}/pids.current", f"{CG}/docker/{cid}/memory.current"),
        (f"{CG}/pids/docker/{cid}/pids.current", f"{CG}/memory/docker/{cid}/memory.usage_in_bytes"),
        (f"{CG}/pids/system.slice/docker-{cid}.scope/pids.current",
         f"{CG}/memory/system.slice/docker-{cid}.scope/memory.usage_in_bytes"),
    ]
    for p, m in cands:
        if os.path.exists(p):
            return p, (m if os.path.exists(m) else None)
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("prefix")
    ap.add_argument("stop")
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--watch-uid", type=int, action="append")
    ap.add_argument("--emergency", action="store_true")
    a = ap.parse_args()
    watch = a.watch_uid or [65534]
    os.makedirs(a.out, exist_ok=True)
    log = open(os.path.join(a.out, "sampler.tsv"), "w")
    ev = open(os.path.join(a.out, "sampler-events.txt"), "a")
    cols = ["ts", "load1", "procs_total"] + [f"uid{u}" for u in watch] + \
        ["uid_high", "uid_high_zombie", "uid_ge1000_other", "memavail_mb", "ct_pids", "ct_mem_mb", "high_uids_seen"]
    log.write("\t".join(cols) + "\n")
    start = datetime.now(timezone.utc)
    seen, ids, inspected, cgp, created = set(), {}, set(), {}, {}
    last_ids, emergency = 0.0, False
    peak = {"procs_total": 0, "uid_high": 0, "uid_high_zombie": 0, "high_uids_seen": 0, "ct_pids": 0,
            "ct_mem_mb": 0, "load1": 0.0, "memavail_min_mb": 10 ** 9}
    for u in watch:
        peak[f"uid{u}"] = 0
    while not os.path.exists(a.stop):
        t0 = time.time()
        if t0 - last_ids > 2:
            try:
                r = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
                                   capture_output=True, text=True, timeout=20)
                ids = {l.split()[0]: l.split()[1] for l in r.stdout.splitlines()
                       if len(l.split()) > 1 and l.split()[1].startswith(a.prefix)}
            except Exception as e:  # noqa: BLE001
                ev.write("%s ids_error %r\n" % (ts(), e))
            last_ids = t0
            for cid, name in ids.items():
                if cid in inspected:
                    continue
                inspected.add(cid)
                cgp[cid] = cg_paths(cid)
                try:
                    r = subprocess.run(["docker", "inspect", cid], capture_output=True, text=True, timeout=20)
                    d = json.loads(r.stdout)[0]
                    hc = d["HostConfig"]
                    created[cid] = d.get("Created", "")
                    ev.write("%s inspect %s pids_limit=%s memory=%s nano_cpus=%s init=%s user=%r cgroup=%s\n" % (
                        ts(), name, hc.get("PidsLimit"), hc.get("Memory"), hc.get("NanoCpus"), hc.get("Init"),
                        d["Config"].get("User"), cgp[cid][0]))
                except Exception as e:  # noqa: BLE001
                    ev.write("%s inspect_error %s %r\n" % (ts(), name, e))
        total = nh = zh = other = 0
        nw = {u: 0 for u in watch}
        for e in os.listdir("/proc"):
            if not e.isdigit():
                continue
            try:
                with open("/proc/%s/status" % e) as h:
                    st = uid = None
                    for line in h:
                        if line.startswith("State:"):
                            st = line.split()[1]
                        elif line.startswith("Uid:"):
                            uid = int(line.split()[1])
                            break
            except OSError:
                continue
            total += 1
            if uid in nw:
                nw[uid] += 1
            elif uid is not None and uid >= 100000:
                nh += 1
                seen.add(uid)
                zh += st == "Z"
            elif uid is not None and uid >= 1000:
                other += 1
        with open("/proc/meminfo") as h:
            ma = next(int(l.split()[1]) // 1024 for l in h if l.startswith("MemAvailable"))
        load1 = float(open("/proc/loadavg").read().split()[0])
        cp = cm = 0
        found = False
        for cid in list(ids):
            p, m = cgp.get(cid, (None, None))
            try:
                if p:
                    cp += int(open(p).read())
                    found = True
                if m:
                    cm += int(open(m).read()) // 1048576
            except (OSError, ValueError):
                pass
        if ids and not found:
            cp = cm = -1
        row = [ts(), "%.2f" % load1, str(total)] + [str(nw[u]) for u in watch] + \
            [str(nh), str(zh), str(other), str(ma), str(cp), str(cm), str(len(seen))]
        log.write("\t".join(row) + "\n")
        log.flush()
        for k, v in [("procs_total", total), ("uid_high", nh), ("uid_high_zombie", zh), ("high_uids_seen", len(seen)),
                     ("ct_pids", cp), ("ct_mem_mb", cm), ("load1", load1)] + [(f"uid{u}", nw[u]) for u in watch]:
            peak[k] = max(peak[k], v)
        peak["memavail_min_mb"] = min(peak["memavail_min_mb"], ma)
        if a.emergency and not emergency and (ma < 1200 or total > 30000):
            emergency = True
            mine = []
            for cid, name in ids.items():
                try:
                    c = datetime.fromisoformat(created.get(cid, "")[:26].rstrip("Z") + "+00:00")
                except ValueError:
                    continue
                if c >= start:
                    mine.append(name)
            ev.write("%s EMERGENCY memavail_mb=%d procs_total=%d -> docker rm -f %s\n" % (ts(), ma, total, mine))
            ev.flush()
            for name in mine:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        time.sleep(max(0.0, a.interval - (time.time() - t0)))
    peak["emergency"] = emergency
    json.dump(peak, open(os.path.join(a.out, "sampler-peak.json"), "w"))


if __name__ == "__main__":
    main()
