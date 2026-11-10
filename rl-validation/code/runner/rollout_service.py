#!/usr/bin/env python3
"""Harbor 主机上的 rollout 服务：让另一台 GPU 机上的训练循环不经 SSH 登录就能下发 rollout、取回结果。

什么时候用：训练机（GPU）与 Harbor 主机分开，且训练机不便直接 SSH 登录 Harbor 主机执行命令时
（训练循环 --runner http）。本服务默认只监听 127.0.0.1，外部只能经 SSH 端口转发等隧道到达
（见 train/selfhost/ssh_tunnel.md）；每个请求必须带 X-Token（启动时从环境变量 RL_SERVICE_TOKEN 读，
训练机侧同值）。

接口（JSON）：
  POST /run   {"args": [run_rollouts.py 的参数...]}        -> {"job": "<id>"}
              --out 必须落在 <root>/runs-train/ 下；只跑本目录的 runner/run_rollouts.py
  GET  /job/<id>                                          -> {"state": running|done|failed, "rc": int|null, "log_tail": "..."}
  GET  /pull?out=<--out 同值>                              -> tar.gz：rollouts.jsonl 与 rollouts/ 子树（不含 harbor jobs/）

用法（Harbor 主机，在 rl-validation/code/ 目录下）：
  export RL_SERVICE_TOKEN=<随机长串，训练机侧用同一个值>
  mkdir -p runs-train && setsid nohup python3 runner/rollout_service.py \
      > runs-train/service.log 2>&1 < /dev/null &
只用标准库。
"""
from __future__ import annotations

import io
import json
import os
import secrets
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent          # rl-validation/code/
RUNS = ROOT / "runs-train"
TOKEN = os.environ.get("RL_SERVICE_TOKEN", "")
BIND = os.environ.get("RL_SERVICE_BIND", "127.0.0.1")
PORT = int(os.environ.get("RL_SERVICE_PORT", "19000"))
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()


def _out_ok(out: str) -> Path | None:
    p = Path(out).resolve()
    return p if str(p).startswith(str(RUNS.resolve()) + os.sep) else None


def _start(args: list[str]) -> str:
    if "--out" not in args:
        raise ValueError("缺 --out")
    out = _out_ok(args[args.index("--out") + 1])
    if out is None:
        raise ValueError(f"--out 必须在 {RUNS} 下")
    out.mkdir(parents=True, exist_ok=True)
    jid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
    log = out / f"service-job-{jid}.log"
    env = {**os.environ, "RL_SELFHOST_KEY": os.environ.get("RL_SELFHOST_KEY", "selfhost-no-auth")}
    env.pop("RL_SERVICE_TOKEN", None)
    proc = subprocess.Popen([sys.executable, str(ROOT / "runner/run_rollouts.py"), *args], cwd=ROOT, env=env,
                            stdout=open(log, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    with LOCK:
        JOBS[jid] = {"proc": proc, "log": log, "args": args}
    return jid


def _status(jid: str) -> dict | None:
    with LOCK:
        j = JOBS.get(jid)
    if j is None:
        return None
    rc = j["proc"].poll()
    tail = ""
    try:
        tail = j["log"].read_text(errors="replace")[-3000:]
    except OSError:
        pass
    return {"state": "running" if rc is None else ("done" if rc == 0 else "failed"), "rc": rc, "log_tail": tail}


def _pack(out: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("rollouts.jsonl",):
            if (out / name).is_file():
                tf.add(out / name, arcname=name)
        if (out / "rollouts").is_dir():
            tf.add(out / "rollouts", arcname="rollouts")
    return buf.getvalue()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        sys.stderr.write(time.strftime("%H:%M:%S ") + (fmt % a) + "\n")

    def _send(self, code: int, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _auth(self) -> bool:
        if not TOKEN or not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            self._json(403, {"error": "bad token"})
            return False
        return True

    def do_POST(self):
        if not self._auth():
            return
        if urlsplit(self.path).path != "/run":
            return self._json(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            jid = _start([str(a) for a in body["args"]])
        except Exception as e:  # noqa: BLE001
            return self._json(400, {"error": f"{type(e).__name__}: {e}"})
        self._json(200, {"job": jid})

    def do_GET(self):
        if not self._auth():
            return
        u = urlsplit(self.path)
        if u.path.startswith("/job/"):
            st = _status(u.path[len("/job/"):])
            return self._json(200, st) if st else self._json(404, {"error": "no such job"})
        if u.path == "/pull":
            out = _out_ok((parse_qs(u.query).get("out") or [""])[0])
            if out is None or not out.is_dir():
                return self._json(404, {"error": "no such out"})
            return self._send(200, _pack(out), "application/gzip")
        self._json(404, {"error": "not found"})


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("需要环境变量 RL_SERVICE_TOKEN")
    RUNS.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((BIND, PORT), H)
    srv.daemon_threads = True
    print(f"rollout service on {BIND}:{PORT}, runs under {RUNS}", flush=True)
    srv.serve_forever()
