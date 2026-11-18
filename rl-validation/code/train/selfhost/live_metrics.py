#!/usr/bin/env python3
"""训练旁路的实时指标：把「步内」的数值写进 SwanLab，与 train_art.py 的每步曲线放在同一个看板里。

train_art.py 只在一步训练完成后记一行（一步要 20 分钟以上），步内什么都看不到。本脚本只读、不碰训练进程：
  - <run-dir>/token_log.jsonl（token_proxy 每个模型请求一行）：请求数、出错数（非 200）、prompt/completion tokens
  - <run-dir>/train.log 里最新的 rollout job id -> 经隧道问 rollout 服务 /job/<id>，解析 "[done] ... reward=…"
  - nvidia-smi：显存、利用率
每 --interval 秒采一次，记到 SwanLab 实验 <run-dir 名>-live（同一 swanlog 目录，swanlab watch 里一起显示）。

用法（GPU 机；--runner http 时需要 RL_SERVICE_TOKEN 与训练循环同值）：
  export RL_SERVICE_TOKEN=<与 rollout_service.py 相同>
  python train/selfhost/live_metrics.py --run-dir runs/<run>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

DONE_RE = re.compile(r"\[done\]\s+\S+\s+(\S+)\s+reward=(\S+)\s+env_error=(\S+)\s+turns=(\d+)\s+tools=(\d+)\s+search=(\d+)\s+([\d.]+)s")
JOB_RE = re.compile(r"\[runner\] http job (\S+):")


def gpu() -> dict:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,utilization.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout.split(",")
        return {"gpu/mem_gib": float(out[0]) / 1024, "gpu/util_pct": float(out[1])}
    except Exception:  # noqa: BLE001
        return {}


def job_log(service: str, token: str, jid: str) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"{service}/job/{jid}", headers={"X-Token": token})
    try:
        with opener.open(req, timeout=20) as r:
            return json.loads(r.read()).get("log_tail", "")
    except Exception:  # noqa: BLE001
        return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", type=Path, required=True)
    ap.add_argument("--service-url", default="http://127.0.0.1:19000")
    ap.add_argument("--interval", type=int, default=15)
    args = ap.parse_args()
    import swanlab

    run = swanlab.init(project="websearch-rl-verify", experiment_name=args.run_dir.name + "-live", mode="local",
                       logdir=str(args.run_dir / "swanlog"))
    token = os.environ.get("RL_SERVICE_TOKEN", "")
    tl = args.run_dir / "token_log.jsonl"
    pos, n_req, n_err, comp_tok, max_prompt = 0, 0, 0, 0, 0
    seen: set[str] = set()
    n_ro, tick, t0 = 0, 0, time.time()
    while True:
        last_prompt = None
        if tl.is_file():
            with tl.open() as f:
                f.seek(pos)
                for line in f:
                    if not line.endswith("\n"):
                        break
                    pos += len(line.encode())
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    n_req += 1
                    if d.get("status") != 200:
                        n_err += 1
                    u = (d.get("response") or {}).get("usage") or {}
                    comp_tok += u.get("completion_tokens") or 0
                    if u.get("prompt_tokens"):
                        last_prompt = u["prompt_tokens"]
                        max_prompt = max(max_prompt, last_prompt)
        row = {"live/model_requests": n_req, "live/request_errors": n_err, "live/completion_tokens_k": comp_tok / 1000,
               "live/max_prompt_tokens_k": max_prompt / 1000, **gpu()}
        if last_prompt:
            row["live/last_prompt_tokens_k"] = last_prompt / 1000
        run.log(row, step=tick)

        log = (args.run_dir / "train.log").read_text(errors="replace") if (args.run_dir / "train.log").is_file() else ""
        jobs = JOB_RE.findall(log)
        if jobs and token:
            for m in DONE_RE.finditer(job_log(args.service_url, token, jobs[-1])):
                key = f"{jobs[-1]}/{m.group(1)}"
                if key in seen:
                    continue
                seen.add(key)
                run.log({"rollout/reward": float(m.group(2)), "rollout/env_error": float(m.group(3) == "True"),
                         "rollout/turns": int(m.group(4)), "rollout/tool_calls": int(m.group(5)),
                         "rollout/search_calls": int(m.group(6)), "rollout/seconds": float(m.group(7))}, step=n_ro)
                n_ro += 1
        tick += 1
        time.sleep(max(1, args.interval - (time.time() - t0) % args.interval))


if __name__ == "__main__":
    main()
