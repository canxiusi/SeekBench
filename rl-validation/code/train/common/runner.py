"""调用 runner/run_rollouts.py（本机、经 SSH 到 Harbor 主机、或经 HTTP 调 rollout_service.py），
或在 --dry-run 时调用模拟执行器。

run_rollouts.py 的接口见 runner/README.md：
  python runner/run_rollouts.py --base-url <url> --model <name> --api-key-env <ENV>
      --tasks <ids|train|holdout|all> --n-per-task N --concurrency K --search on|off --out DIR --tag TAG

两个细节（读 run_rollouts.py 源码确认）：
- 同一 --out、同一 --tag 重复调用时，它会在已有 attempt 之后「再跑 N 个」，不是补齐到 N。
  所以断点续跑要先数已完成的条数，只给缺的题补缺的次数（见 RolloutRunner.run 里的 remaining 逻辑）。
- --concurrency 上限默认 3（run_rollouts.py 的 MAX_PROJECT_CONTAINERS，可用环境变量 RL_MAX_CONTAINERS 调整）。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

RL_ROOT = Path(__file__).resolve().parents[2]  # rl-validation/code/


@dataclass
class RunnerConfig:
    mode: str = "local"  # local | ssh | http | mock
    python: str = "python3"
    runner_path: str = str(RL_ROOT / "runner" / "run_rollouts.py")
    concurrency: int = 3
    search: str = "on"
    extra_args: list[str] = field(default_factory=list)  # 原样追加给 run_rollouts.py
    # ssh 模式：训练循环在 GPU 机上，Harbor 在另一台主机
    remote_host: str = ""          # user@host
    remote_port: int = 0           # 0 = 不传 -p，用 ~/.ssh/config 里别名的端口
    remote_sshpass: bool = False   # True 时用 `sshpass -e`（密码放 SSHPASS 环境变量，不上命令行）
    remote_root: str = ""          # ssh/http 模式必填：远端 rl-validation/code/ 目录的绝对路径
    remote_env_file: str = ""      # 远端 source 的文件，里面 export API key 等；避免 key 出现在命令行
    remote_inline_env: dict[str, str] = field(default_factory=dict)  # 非机密的环境变量（如自建 vLLM 的占位 key）
    # http 模式：Harbor 主机上的 runner/rollout_service.py，经 SSH 端口转发等隧道到达（见 train/selfhost/ssh_tunnel.md）
    service_url: str = "http://127.0.0.1:19000"
    service_token_env: str = "RL_SERVICE_TOKEN"
    # mock 模式
    mock_seed: int = 0


def _count_done(jsonl: Path, tag: str) -> dict[str, int]:
    done: dict[str, int] = {}
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if r.get("tag") == tag:
                    done[r["task_id"]] = done.get(r["task_id"], 0) + 1
    return done


class RolloutRunner:
    def __init__(self, cfg: RunnerConfig, log=print):
        self.cfg = cfg
        self.log = log

    # ------------------------------------------------------------------
    def run(self, *, base_url: str, model: str, api_key_env: str, tasks: list[str], n_per_task: int,
            out_dir: Path, tag: str) -> Path:
        """跑完返回本地的 rollouts.jsonl 路径。tasks 是展开后的 task_id 列表。"""
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        jsonl = out_dir / "rollouts.jsonl"
        if self.cfg.mode == "ssh":
            self._pull(out_dir)  # 续跑时先把远端已有结果拉回来再数
        elif self.cfg.mode == "http":
            self._http_pull(out_dir)
        done = _count_done(jsonl, tag)
        remaining: dict[int, list[str]] = {}
        for t in tasks:
            k = n_per_task - done.get(t, 0)
            if k > 0:
                remaining.setdefault(k, []).append(t)
        if not remaining:
            self.log(f"[runner] tag={tag} 已全部完成，跳过")
            return jsonl
        for k, ts in sorted(remaining.items(), reverse=True):
            t0 = time.time()
            self.log(f"[runner] tag={tag} model={model} tasks={len(ts)} x {k} mode={self.cfg.mode}")
            if self.cfg.mode == "mock":
                from train.common.mock_runner import mock_run_rollouts
                mock_run_rollouts(model=model, tasks=ts, n_per_task=k, out_dir=out_dir, tag=tag,
                                  seed=self.cfg.mock_seed, start_attempts={t: done.get(t, 0) for t in ts})
            elif self.cfg.mode == "local":
                self._run_local(base_url, model, api_key_env, ts, k, out_dir, tag)
            elif self.cfg.mode == "ssh":
                self._run_ssh(base_url, model, api_key_env, ts, k, out_dir, tag)
            elif self.cfg.mode == "http":
                self._run_http(base_url, model, api_key_env, ts, k, out_dir, tag)
            else:
                raise ValueError(self.cfg.mode)
            self.log(f"[runner] tag={tag} batch done in {time.time() - t0:.0f}s")
        return jsonl

    # ------------------------------------------------------------------
    def _args(self, base_url, model, api_key_env, tasks, n, out, tag) -> list[str]:
        return ["--base-url", base_url, "--model", model, "--api-key-env", api_key_env,
                "--tasks", ",".join(tasks), "--n-per-task", str(n),
                "--concurrency", str(self.cfg.concurrency), "--search", self.cfg.search,
                "--out", str(out), "--tag", tag, *self.cfg.extra_args]

    def _run_local(self, base_url, model, api_key_env, tasks, n, out_dir, tag) -> None:
        if not os.environ.get(api_key_env):
            raise SystemExit(f"环境变量 {api_key_env} 未设置（run_rollouts.py 从这里读 key）")
        cmd = [self.cfg.python, self.cfg.runner_path, *self._args(base_url, model, api_key_env, tasks, n,
                                                                    out_dir, tag)]
        self.log("[runner] $ " + " ".join(shlex.quote(c) for c in cmd))
        subprocess.run(cmd, check=True)

    def _ssh_prefix(self) -> list[str]:
        port = ["-p", str(self.cfg.remote_port)] if self.cfg.remote_port else []
        base = ["ssh", *port, "-o", "ServerAliveInterval=60", "-o", "ServerAliveCountMax=10", self.cfg.remote_host]
        return (["sshpass", "-e"] + base) if self.cfg.remote_sshpass else base

    def _remote_out(self, out_dir: Path) -> str:
        if not self.cfg.remote_root:
            raise SystemExit("--runner ssh/http 需要 --remote-root（远端 rl-validation/code/ 目录的绝对路径）")
        return f"{self.cfg.remote_root}/runs-train/{out_dir.parent.name}/{out_dir.name}"

    def _run_ssh(self, base_url, model, api_key_env, tasks, n, out_dir, tag) -> None:
        rout = self._remote_out(out_dir)
        args = self._args(base_url, model, api_key_env, tasks, n, rout, tag)
        remote = f"cd {shlex.quote(self.cfg.remote_root)} && "
        if self.cfg.remote_env_file:
            remote += f"set -a && . {shlex.quote(self.cfg.remote_env_file)} && set +a && "
        for k, v in self.cfg.remote_inline_env.items():
            remote += f"export {k}={shlex.quote(v)} && "
        remote += f"{self.cfg.python} runner/run_rollouts.py " + " ".join(shlex.quote(a) for a in args)
        cmd = self._ssh_prefix() + [remote]
        self.log("[runner] $ ssh ... " + remote)
        subprocess.run(cmd, check=True)
        self._pull(out_dir)

    def _pull(self, out_dir: Path) -> None:
        rout = self._remote_out(out_dir)
        ssh = f"ssh -p {self.cfg.remote_port}" if self.cfg.remote_port else "ssh"
        cmd = ["rsync", "-az", "-e", ssh, f"{self.cfg.remote_host}:{rout}/", f"{out_dir}/"]
        if self.cfg.remote_sshpass:
            cmd = ["sshpass", "-e"] + cmd
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode not in (0, 23):  # 23 = 远端目录还不存在（首次）
            print(r.stderr, file=sys.stderr)
            raise SystemExit(f"rsync 拉取失败 rc={r.returncode}")

    # ------------------------------------------------------------------ http 模式
    def _http(self, method: str, path: str, body: dict | None = None, timeout: int = 120) -> bytes:
        import urllib.request
        req = urllib.request.Request(self.cfg.service_url.rstrip("/") + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-Token": os.environ.get(self.cfg.service_token_env, ""),
                                              "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 本机隧道，不走代理
        with opener.open(req, timeout=timeout) as r:
            return r.read()

    def _run_http(self, base_url, model, api_key_env, tasks, n, out_dir, tag) -> None:
        rout = self._remote_out(out_dir)
        args = self._args(base_url, model, api_key_env, tasks, n, rout, tag)
        jid = json.loads(self._http("POST", "/run", {"args": args}))["job"]
        self.log(f"[runner] http job {jid}: run_rollouts {' '.join(args[:12])} ...")
        fails = 0
        while True:
            time.sleep(30)
            try:
                st = json.loads(self._http("GET", f"/job/{jid}"))
                fails = 0
            except Exception as e:  # noqa: BLE001 隧道抖动时重试，连续 20 次（约 10 分钟）失败才放弃
                fails += 1
                self.log(f"[runner] http 查询失败 {fails}/20: {e}")
                if fails >= 20:
                    raise
                continue
            if st["state"] != "running":
                break
        if st["state"] != "done":
            raise SystemExit(f"rollout job {jid} 失败 rc={st['rc']}\n{st['log_tail']}")
        self._http_pull(out_dir)

    def _http_pull(self, out_dir: Path) -> None:
        import io
        import tarfile
        import urllib.error
        from urllib.parse import quote
        try:
            data = self._http("GET", "/pull?out=" + quote(self._remote_out(out_dir)), timeout=600)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return  # 首次：远端还没有这个目录
            raise
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            tf.extractall(out_dir, filter="data")
