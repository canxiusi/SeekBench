"""--dry-run 用：假的 ART 后端/模型 + 模拟 token_proxy 日志。

真实的 art.Trajectory / TrajectoryGroup / ChatCompletionsExchange（openpipe-art 0.5.23）照常构造，
FakeBackend.train 里还会调用真实的 Trajectory.histories() 看 ART 会把每条 rollout 的多次请求连成几条序列，
所以 exchange 构造、前缀合并这两件事在 dry-run 里是真跑的；只有 GPU 上的前向/反向和 vLLM 是假的。

模拟 token：每条消息 = [角色 token] + 每个词一个 token + [结束 token]；prompt 末尾是 assistant 角色 token，
生成 = 词 token + 结束 token。于是「回传时保留推理」的 rollout 每轮 prompt 恰好是上一轮 prompt+生成 的延伸，
「回传时丢了推理」的会断开——和真实 Qwen3.6 模板 + preserve_thinking 的行为一致。
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace

from train.selfhost.token_proxy import request_key, response_sig, rewrite

ROLE = {"system": 1, "user": 2, "assistant": 3, "tool": 4}
END = 5


def _w(word: str) -> int:
    return 100 + int(hashlib.md5(word.encode()).hexdigest()[:6], 16)


def _words(m: dict) -> list[str]:
    parts = []
    for f in ("reasoning_content", "reasoning"):
        if isinstance(m.get(f), str):
            parts.append(m[f])
    c = m.get("content")
    if isinstance(c, str):
        parts.append(c)
    for tc in m.get("tool_calls") or []:
        parts.append(tc["function"]["name"] + " " + str(tc["function"].get("arguments", "")))
    return " ".join(parts).split()


def _msg_tokens(m: dict) -> list[int]:
    return [ROLE.get(m["role"], 9)] + [_w(x) for x in _words(m)] + [END]


def fake_vllm_response(req: dict, gen: dict) -> dict:
    prompt = [t for m in req["messages"] for t in _msg_tokens(m)] + [ROLE["assistant"]]
    comp = [_w(x) for x in _words(gen)] + [END]
    lps = [-0.05 - (i % 7) * 0.1 for i in range(len(comp))]
    return {"id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()), "model": req["model"],
            "prompt_token_ids": prompt,
            "choices": [{"index": 0, "message": {**gen, "content": gen.get("content")},
                         "finish_reason": "tool_calls" if gen.get("tool_calls") else "stop",
                         "token_ids": comp,
                         "logprobs": {"content": [{"token": f"token_id:{t}", "logprob": lp, "bytes": None,
                                                   "top_logprobs": []} for t, lp in zip(comp, lps)]}}],
            "usage": {"prompt_tokens": len(prompt), "completion_tokens": len(comp),
                      "total_tokens": len(prompt) + len(comp)}}


def synth_token_log(rollouts_jsonl: Path, log_path: Path, ctk: dict) -> int:
    """读 mock runner 写的 capture.jsonl，按 token_proxy 的日志格式补写记录（模拟代理在线时的效果）。"""
    from train.common.rollouts import load_rollouts
    n = 0
    with open(log_path, "a", encoding="utf-8") as f:
        for ro in load_rollouts(rollouts_jsonl):
            for rec in ro.load_capture():
                req, gen = rec.get("request"), (rec.get("response") or {}).get("message")
                if not isinstance(req, dict) or not gen:
                    continue
                f.write(json.dumps({"key": request_key(req), "resp_sig": response_sig(gen), "t_start": time.time(), "t_end": time.time() + 1,
                                    "status": 200, "request_sent": rewrite(req, ctk),
                                    "response": fake_vllm_response(req, gen)}, ensure_ascii=False) + "\n")
                n += 1
    return n


class FakeModel:
    def __init__(self, name: str, run_name: str, project: str, base_model: str, **_):
        self.name, self.run_name, self.project, self.base_model = name, run_name, project, base_model
        self._step = 0
        self.inference_base_url = "http://127.0.0.1:0/v1 (fake vLLM)"

    async def register(self, backend, _openai_client_config=None):
        self.backend = backend
        backend.model = self

    async def get_step(self) -> int:
        return self._step

    def get_inference_name(self, step: int | None = None) -> str:
        return f"{self.name}@{self._step if step is None else step}"


class FakeBackend:
    def __init__(self, path: str | None = None, **_):
        self.path = path

    async def train(self, model, trajectory_groups, *, learning_rate=5e-6, loss_fn="cispo", **kw):
        import art
        groups = list(trajectory_groups)
        n_traj = n_hist = n_tok = 0
        for g in groups:
            assert isinstance(g, art.TrajectoryGroup), type(g)
            for t in g.trajectories:
                assert isinstance(t, art.Trajectory)
                assert t.exchanges.chat_completions, "trajectory 没有 exchange"
                hs = t.histories()  # 真实 ART 逻辑：按前缀关系把多次请求连成序列
                n_traj += 1
                n_hist += len(hs)
                for ex in t.exchanges.chat_completions:
                    n_tok += len(ex.response.choices[0].model_extra.get("token_ids") or [])
        model._step += 1
        loss = -0.01 * n_traj + 0.001 * math.sin(model._step)
        return SimpleNamespace(step=model._step, checkpoint_path=f"{self.path}/fake/{model._step:04d}", metrics={
            "loss/train": loss, "loss/entropy": 0.7, "loss/kl_div": 1e-4, "loss/kl_policy_ref": 2e-4,
            "dry_run/n_trajectories": n_traj, "dry_run/n_histories": n_hist, "dry_run/sampled_tokens": n_tok})
