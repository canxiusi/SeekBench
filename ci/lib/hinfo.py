#!/usr/bin/env python3
"""One-line JSON summary of a Harbor trial directory: rewards, exception, phase durations, artifact manifest,
shape of the returned /app (file count, symlinks), and artifact-transfer error counts from trial.log.

Usage: hinfo.py <trial_dir> [--model-file REL]   (REL: optional path under artifacts/app to report as
file / symlink / absent, e.g. a module the task's fix lives in)
"""
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path


def dur(d, k):
    v = d.get(k) or {}
    try:
        a = datetime.fromisoformat(v["started_at"].replace("Z", "+00:00"))
        b = datetime.fromisoformat(v["finished_at"].replace("Z", "+00:00"))
        return round((b - a).total_seconds(), 1)
    except Exception:  # noqa: BLE001
        return None


def tree(p, limit=12):
    if not os.path.lexists(p):
        return None
    rows = []
    for root, dirs, files in os.walk(p):
        for n in sorted(dirs + files):
            q = os.path.join(root, n)
            rel = os.path.relpath(q, p)
            if os.path.islink(q):
                rows.append("%s->%s" % (rel, os.readlink(q)))
            elif os.path.isfile(q):
                try:
                    h = hashlib.sha256(open(q, "rb").read()).hexdigest()[:16]
                except OSError:
                    h = "unreadable"
                rows.append("%s:%d:%s" % (rel, os.path.getsize(q), h))
        if len(rows) > limit:
            break
    return rows[:limit]


def main():
    t = Path(sys.argv[1])
    model = sys.argv[sys.argv.index("--model-file") + 1] if "--model-file" in sys.argv else None
    out = {}
    try:
        d = json.loads((t / "result.json").read_text())
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": "NO_RESULT " + type(exc).__name__}))
        return
    out["rewards"] = (d.get("verifier_result") or {}).get("rewards")
    out["exc"] = (d.get("exception_info") or {}).get("exception_type")
    out["exc_msg"] = str((d.get("exception_info") or {}).get("exception_message") or "")[:200] or None
    out["env_setup_s"] = dur(d, "environment_setup")
    out["agent_s"] = dur(d, "agent_execution")
    out["verifier_s"] = dur(d, "verifier")
    try:
        man = json.loads((t / "artifacts" / "manifest.json").read_text())
        out["manifest"] = [{k: x.get(k) for k in ("source", "status", "type")} for x in man] if isinstance(man, list) else man
    except Exception as exc:  # noqa: BLE001
        out["manifest"] = "unreadable:" + type(exc).__name__
    app = t / "artifacts" / "app"
    if app.is_dir():
        allp = list(app.rglob("*"))
        out["art_app_files"] = len([p for p in allp if p.is_file() or p.is_symlink()])
        out["art_app_links"] = [str(p.relative_to(app)) + "->" + os.readlink(p) for p in allp
                                if p.is_symlink() and ".venv" not in p.parts][:8]
        if model:
            m = app / model
            out["art_app_model"] = "symlink" if m.is_symlink() else ("file" if m.is_file() else "absent")
    else:
        out["art_app_files"] = None
    out["art_top"] = sorted(os.listdir(t / "artifacts")) if (t / "artifacts").is_dir() else None
    la = t / "artifacts" / "logs" / "agent"
    if la.is_dir():
        out["art_logs_agent"] = tree(la)
    out["trial_agent_dir"] = tree(t / "agent")
    log = t / "trial.log"
    if log.is_file():
        text = log.read_text(errors="replace")
        out["log_abslink"] = text.count("AbsoluteLinkError")
        out["log_failed_download"] = text.count("Failed to download artifact")
        out["log_invalid_symlink"] = text.count("invalid symlink")
        out["log_fail_lines"] = [l.strip()[:220] for l in text.splitlines()
                                 if "Failed to download" in l or "invalid symlink" in l or "Failed to upload" in l][:4]
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
