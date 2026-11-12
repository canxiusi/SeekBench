"""--dry-run 用的模拟 rollout 执行器：不连 Harbor、不调模型，按 run_rollouts.py 的真实输出格式造数据。

产出与 runner/run_rollouts.py 一致（字段对照其 run_one / build_conversations）：
  <out>/rollouts.jsonl
  <out>/rollouts/<task>/<tag>__a<k>/messages.json   {"format","tools","messages","chains","main_chain_index",...}
  <out>/rollouts/<task>/<tag>__a<k>/capture.jsonl   逐请求 {"seq","request","response":{"message",...},"status"}

奖励模型：p(task, step) = sigmoid(题目难度 + 0.08 * step)，step 从模型名末尾的数字解析
（tinker://.../sampler_weights/step-0007 -> 7；art 的 name@7 -> 7），所以曲线会随步数上升。
约 4% 的 rollout 模拟判分环境故障（reward=null, env_error=true）。
奇数 attempt 的历史 assistant 回传时去掉推理字段，偶数保留——两种情况训练侧都要能处理。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from pathlib import Path

TOOLS = [
    {"type": "function", "function": {
        "name": "bash", "description": "Run a shell command in the task container.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                       "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "websearch_search", "description": "Search the web (search MCP).",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "edit", "description": "Replace text in a file.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
            "required": ["path", "old", "new"]}}},
]
SYSTEM = "You are opencode, a coding agent. Use the tools to complete the task in /app."


def _difficulty(task_id: str) -> float:
    h = int(hashlib.sha1(task_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return -2.5 + 4.0 * h  # [-2.5, 1.5]


def _step_of(model: str) -> int:
    m = re.search(r"(\d+)\D*$", model)
    return int(m.group(1)) if m else 0


def _sig(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _gen_turn(rng: random.Random, task_id: str, t: int, last: bool, search_rate: float) -> dict:
    if last:
        return {"role": "assistant", "content": f"Done. Patched {task_id} and ran the tests.",
                "reasoning_content": "All checks pass; summarising the change."}
    if rng.random() < search_rate:
        name, args = "websearch_search", {"query": f"{task_id.split('-', 2)[-1]} changelog breaking change {t}"}
    elif rng.random() < 0.3:
        name, args = "edit", {"path": "src/app.py", "old": f"x{t}", "new": f"y{t}"}
    else:
        name, args = "bash", {"command": f"cd /app && grep -rn 'TODO{t}' src | head"}
    return {"role": "assistant", "content": None,
            "reasoning_content": f"Step {t}: I should look at {name} output before editing.",
            "tool_calls": [{"id": f"call_{t:03d}_{rng.randrange(1 << 30):x}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


def _tool_result(rng: random.Random, call: dict) -> dict:
    name = call["function"]["name"]
    body = {"bash": "src/app.py:12: # TODO handle namespace\n",
            "websearch_search": "1. Release notes v6.1: separator changed from ':' to '::' ...",
            "edit": "ok"}[name]
    return {"role": "tool", "tool_call_id": call["id"], "content": body * rng.randint(1, 4)}


def _echo(gen: dict, keep_reasoning: bool) -> dict:
    """agent 把上一轮 assistant 回传进下一请求时的形态。"""
    e = {k: v for k, v in gen.items() if keep_reasoning or k not in ("reasoning_content", "reasoning")}
    if e.get("content") is None:
        e["content"] = ""
    return e


def mock_one(rng: random.Random, model: str, task_id: str, attempt: int, tag: str, rdir: Path) -> dict:
    step = _step_of(model)
    p = _sig(_difficulty(task_id) + 0.08 * step)
    env_error = rng.random() < 0.04
    reward = None if env_error else (1 if rng.random() < p else 0)
    n_turns = rng.randint(3, 8)
    search_rate = 0.25 + 0.02 * min(step, 10)
    keep_reasoning = attempt % 2 == 0

    user = {"role": "user", "content": f"# Task {task_id}\nThe SDK was upgraded; fix the app so the tests pass."}
    history = [{"role": "system", "content": SYSTEM}, user]   # 发给端点的（回传形态）
    full = [{"role": "system", "content": SYSTEM}, user]      # messages.json 里的（实际生成形态）
    caps = [{"seq": 1, "t_start": 0.0, "t_end": 0.1, "method": "POST", "path": "/chat/completions",
             "status": 200,
             "request": {"model": model, "stream": True,
                         "messages": [{"role": "system", "content": "Generate a short title."}, user]},
             "response": {"message": {"role": "assistant", "content": "Fix SDK upgrade"},
                          "finish_reason": "stop", "usage": None, "model": model, "id": "t", "n_chunks": 3}}]
    turns = []
    n_search = n_tools = 0
    for t in range(n_turns):
        seq = len(caps) + 1
        req = {"model": model, "stream": True, "tools": TOOLS, "messages": json.loads(json.dumps(history))}
        gen = _gen_turn(rng, task_id, t, last=(t == n_turns - 1), search_rate=search_rate)
        usage = {"prompt_tokens": 400 + 120 * t, "completion_tokens": 60}
        caps.append({"seq": seq, "t_start": float(seq), "t_end": seq + 0.5, "method": "POST",
                     "path": "/chat/completions", "status": 200, "request": req,
                     "response": {"message": gen, "finish_reason": "tool_calls" if gen.get("tool_calls") else "stop",
                                  "usage": usage, "model": model, "id": f"r{seq}", "n_chunks": 10}})
        turns.append({"seq": seq, "status": 200, "usage": usage, "finish_reason": None, "generated": True})
        full.append(gen)
        history.append(_echo(gen, keep_reasoning))
        for call in gen.get("tool_calls") or []:
            n_tools += 1
            n_search += call["function"]["name"].startswith("websearch_")
            res = _tool_result(rng, call)
            full.append(res)
            history.append(res)

    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "capture.jsonl").write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in caps))
    doc = {"format": "openai-chat", "source": "mock", "task_id": task_id, "attempt": attempt, "tag": tag,
           "model": model, "reward": reward, "tools": TOOLS, "messages": full, "main_chain_index": 1,
           "chains": [
               {"chain_index": 0, "has_tools": False, "n_requests": 1, "tools": None,
                "messages": caps[0]["request"]["messages"], "turns": [{"seq": 1, "generated": True}]},
               {"chain_index": 1, "has_tools": True, "n_requests": n_turns, "tools": TOOLS,
                "messages": full, "turns": turns}],
           "usage_total": None}
    (rdir / "messages.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1))
    return {"task_id": task_id, "attempt": attempt, "tag": tag, "model": model,
            "reward": reward, "env_error": env_error,
            "error": "no reward.json (mock env failure)" if env_error else None,
            "n_turns": n_turns, "n_tool_calls": n_tools, "n_search_calls": n_search,
            "prompt_tokens": sum(400 + 120 * t for t in range(n_turns)), "completion_tokens": 60 * n_turns,
            "duration_s": rng.randint(200, 1500), "messages_path": str(rdir / "messages.json"),
            "trajectory_path": None, "job_dir": str(rdir.parent.parent.parent / "jobs" / task_id / rdir.name),
            "messages_source": "capture", "n_chains": 2}


def mock_run_rollouts(*, model: str, tasks: list[str], n_per_task: int, out_dir: Path, tag: str,
                      seed: int = 0, start_attempts: dict[str, int] | None = None) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl = out_dir / "rollouts.jsonl"
    rng = random.Random(f"{seed}|{model}|{tag}")
    with open(jsonl, "a", encoding="utf-8") as f:
        for i in range(n_per_task):
            for tid in tasks:
                a = (start_attempts or {}).get(tid, 0) + i
                rdir = out_dir / "rollouts" / tid / f"{tag}__a{a}"
                rec = mock_one(rng, model, tid, a, tag, rdir)
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return jsonl
