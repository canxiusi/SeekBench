#!/usr/bin/env python3
"""GPU 机上的「取 token 代理」：夹在 Harbor 服务器 -> vLLM 之间，补上 ART 训练必需的 token id。

为什么需要它：ART 只训练「推理端原样返回的 token」。src/art/preprocessing/tokenize.py 在 exchange 路径上
要求每个 token 都带 EXACT 标记，否则报 "Exchange training requires exact inference-provided token IDs"；
token id 从响应的 prompt_token_ids 和 choices[i].token_ids 读（src/art/preprocessing/vllm_tokens.py）。
ART 自己的客户端为此在请求里加 return_token_ids / return_tokens_as_token_ids，并默认
chat_template_kwargs={"preserve_thinking": True}（src/art/model.py:_default_chat_completion_extra_body）。
但我们的请求是 Harbor 里的 opencode 发的，加不了这些字段，所以由本代理补上。

链路：
  opencode(容器) -> run_rollouts 抓取代理(Harbor 服务器, /r/<rollout_id>) -> SSH 隧道 -> 本代理 -> ART 管的 vLLM

对每个 POST .../chat/completions：
  1. key = sha256(规范化后的原始请求 JSON)。run_rollouts 的抓取代理把同一个请求体原样转发过来，
     它自己的 capture.jsonl 里也存了这个请求体，所以训练时能用同一个 key 把 token 记录对回到具体 rollout。
  2. 改写后发给 vLLM：stream=false、return_token_ids=true、logprobs=true，
     chat_template_kwargs 合并 --chat-template-kwargs（默认 {"preserve_thinking": true}）。
  3. 完整响应（含 prompt_token_ids / token_ids / logprobs）连同实际发出的请求写入 --log（JSONL）。
  4. 原请求要流式就把完整响应拼成 SSE 返回（opencode 用流式），否则原样返回 JSON。

只用标准库。用法：
  python train/selfhost/token_proxy.py --listen 127.0.0.1:18000 --upstream http://127.0.0.1:<vllm 端口>/v1 \
      --log runs/art/token_log.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

_LOCK = threading.Lock()


def request_key(req: dict) -> str:
    """规范化：去掉 cache_control 一类逐请求标记（与 run_rollouts.py 的 _norm 一致），再排序键序列化。"""
    def norm(x):
        if isinstance(x, dict):
            return {k: norm(v) for k, v in x.items() if k != "cache_control"}
        if isinstance(x, list):
            return [norm(v) for v in x]
        return x
    s = json.dumps(norm(req), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def response_sig(msg: dict | None) -> str:
    """生成内容的指纹。同一道题的多次 rollout 第一轮请求逐字节相同（同一 system+instruction），
    只靠 request_key 会把 A 的第一轮响应错配给 B（dry-run 实测踩到），所以再加上生成内容区分。
    run_rollouts 的 assemble_sse 从本代理拼出的 SSE 还原 message，两侧取同样的字段即可对上。"""
    msg = msg or {}
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    calls = [[tc.get("id"), (tc.get("function") or {}).get("name"), (tc.get("function") or {}).get("arguments")]
             for tc in msg.get("tool_calls") or []]
    s = json.dumps([msg.get("content") or "", reasoning, calls], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def rewrite(req: dict, ctk: dict) -> dict:
    out = dict(req)
    out["stream"] = False
    out.pop("stream_options", None)
    out["return_token_ids"] = True   # vLLM：响应带 prompt_token_ids 和 choices[].token_ids（ART 读这两个字段）
    out["logprobs"] = True           # ART 用 choices[].logprobs.content 作采样 logprob（tokenize.py:_choice_logprobs）
    out["chat_template_kwargs"] = {**ctk, **(req.get("chat_template_kwargs") or {})}
    return out


def sse_from_completion(resp: dict, include_usage: bool) -> bytes:
    """把一个非流式 chat.completion 拼成 OpenAI 流式分片（字段与 run_rollouts.py:assemble_sse 解析的一致）。"""
    base = {"id": resp.get("id", "chatcmpl-proxy"), "object": "chat.completion.chunk",
            "created": resp.get("created", int(time.time())), "model": resp.get("model")}
    chunks = []
    for ch in resp.get("choices") or []:
        msg = ch.get("message") or {}
        delta = {"role": "assistant"}
        for f in ("reasoning_content", "reasoning"):
            if isinstance(msg.get(f), str) and msg[f]:
                delta[f] = msg[f]
        if msg.get("content"):
            delta["content"] = msg["content"]
        if msg.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, "id": tc.get("id"), "type": "function",
                                    "function": {"name": tc["function"]["name"],
                                                 "arguments": tc["function"].get("arguments", "")}}
                                   for i, tc in enumerate(msg["tool_calls"])]
        idx = ch.get("index", 0)
        chunks.append({**base, "choices": [{"index": idx, "delta": delta, "finish_reason": None}]})
        chunks.append({**base, "choices": [{"index": idx, "delta": {}, "finish_reason": ch.get("finish_reason")}]})
    if include_usage and resp.get("usage"):
        chunks.append({**base, "choices": [], "usage": resp["usage"]})
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return body.encode("utf-8")


def make_handler(upstream: str, log_path: str, ctk: dict, api_key: str):
    up = urlsplit(upstream.rstrip("/"))
    up_prefix = up.path.rstrip("/")  # 例如 /v1

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _upstream(self, method: str, path: str, body: bytes | None):
            conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=3600)
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
            conn.request(method, up_prefix + path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            conn.close()
            return r.status, data, r.getheader("Content-Type", "application/json")

        def _rest(self) -> str:
            # 客户端可能带 /v1 前缀也可能不带；统一成上游前缀之后的部分
            p = self.path
            return p[len(up_prefix):] if up_prefix and p.startswith(up_prefix) else p

        def do_GET(self):
            try:
                code, data, ctype = self._upstream("GET", self._rest(), None)
            except Exception as e:  # noqa: BLE001
                return self._send(502, json.dumps({"error": str(e)}).encode(), "application/json")
            self._send(code, data, ctype)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            rest = self._rest()
            if not rest.rstrip("/").endswith("/chat/completions"):
                code, data, ctype = self._upstream("POST", rest, raw)
                return self._send(code, data, ctype)
            req = json.loads(raw)
            sent = rewrite(req, ctk)
            t0 = time.time()
            try:
                code, data, _ = self._upstream("POST", rest, json.dumps(sent).encode())
            except Exception as e:  # noqa: BLE001
                return self._send(502, json.dumps({"error": f"upstream: {e}"}).encode(), "application/json")
            t1 = time.time()
            try:
                resp = json.loads(data)
            except json.JSONDecodeError:
                resp = None
            msg = ((resp or {}).get("choices") or [{}])[0].get("message")
            rec = {"key": request_key(req), "resp_sig": response_sig(msg), "t_start": t0, "t_end": t1, "status": code,
                   "request_sent": sent, "response": resp}
            with _LOCK, open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if code != 200 or resp is None:
                return self._send(code, data, "application/json")
            if req.get("stream"):
                inc = bool((req.get("stream_options") or {}).get("include_usage"))
                return self._send(200, sse_from_completion(resp, inc), "text/event-stream")
            return self._send(200, data, "application/json")

    return H


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", default="127.0.0.1:18000", help="只听本机；对外靠 SSH 隧道（见 ssh_tunnel.md）")
    ap.add_argument("--upstream", required=True, help="vLLM 的 OpenAI 地址，如 http://127.0.0.1:8000/v1")
    ap.add_argument("--upstream-api-key", default="default", help="ART 起的 vLLM 默认 api_key='default'（dev/openai_server.py）")
    ap.add_argument("--log", required=True)
    ap.add_argument("--chat-template-kwargs", default='{"preserve_thinking": true}',
                    help="Qwen3.6 模型卡：preserve_thinking 让历史轮的推理留在上下文里；"
                         "这样每轮 prompt 是上一轮的前缀延伸，ART 能把整条 rollout 合成一条序列训练")
    a = ap.parse_args()
    host, port = a.listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)),
                              make_handler(a.upstream, a.log, json.loads(a.chat_template_kwargs), a.upstream_api_key))
    srv.daemon_threads = True
    print(f"token_proxy {a.listen} -> {a.upstream}, log={a.log}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
