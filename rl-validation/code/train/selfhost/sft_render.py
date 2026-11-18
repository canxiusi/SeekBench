#!/usr/bin/env python3
"""把 SFT 样本（messages + tools）渲染成 input_ids 与 labels，只在模型自己的输出上算 loss。

渲染用模型自带的 chat template（与推理时 vLLM 套模板的方式一致），工具定义用推理时真实发给模型的那一份
（从 run_rollouts.py 的 capture.jsonl 取）。整段对话只渲染一次，然后按 `<|im_start|>assistant\n` …
`<|im_end|>` 找出每一轮模型输出（思维链 + 正文 + 工具调用 + 结束符），labels 只在这些位置取值，其余
（system、题面、工具返回——Qwen3 模板把工具返回渲染成 user 轮）为 -100。
不用“逐条前缀渲染求差”：Qwen3 模板对最后一条 assistant 与中间的 assistant 渲染不同（最后一条即使没有
思维链也会补空的 <think></think>），前缀不是完整渲染的前缀。

用法（单独跑 = 统计长度）：
  python train/selfhost/sft_render.py <train.jsonl> --model unsloth/Qwen3-32B-bnb-4bit
"""
from __future__ import annotations

import argparse
import json
import statistics


ASSIST_OPEN, TURN_CLOSE = "<|im_start|>assistant\n", "<|im_end|>"


def build_example(tok, messages: list, tools: list) -> dict:
    text = tok.apply_chat_template(messages, tools=tools, tokenize=False)
    enc = tok(text, add_special_tokens=False, return_offsets_mapping=True)
    ids, offs = enc["input_ids"], enc["offset_mapping"]
    spans, pos = [], 0
    while (a := text.find(ASSIST_OPEN, pos)) != -1:
        b = text.find(TURN_CLOSE, a)
        if b == -1:
            raise ValueError("assistant 轮没有结束符")
        spans.append((a + len(ASSIST_OPEN), b + len(TURN_CLOSE)))
        pos = b
    n_turns = sum(1 for m in messages if m["role"] == "assistant")
    if len(spans) != n_turns:
        raise ValueError(f"找到 {len(spans)} 段模型输出，消息里有 {n_turns} 条 assistant")
    # 消息里带 "train": false 的 assistant 轮保留在上下文里，但不算损失（如老师没写思维链的轮次）
    trainable = [m.get("train", True) for m in messages if m["role"] == "assistant"]
    labels = [-100] * len(ids)
    k = 0
    for j, (s0, e0) in enumerate(offs):
        while k < len(spans) and s0 >= spans[k][1]:
            k += 1
        if k < len(spans) and trainable[k] and s0 >= spans[k][0] and e0 <= spans[k][1]:
            labels[j] = ids[j]
    n_assist = sum(1 for x in labels if x != -100)
    return {"input_ids": ids, "labels": labels, "n_tokens": len(ids), "n_assistant_tokens": n_assist}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl")
    ap.add_argument("--model", default="unsloth/Qwen3-32B-bnb-4bit")
    args = ap.parse_args()
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained(args.model)
    rows = []
    for line in open(args.jsonl, encoding="utf-8"):
        r = json.loads(line)
        ex = build_example(tok, r["messages"], r["tools"])
        rows.append((r["task_id"][6:], r["run"], ex["n_tokens"], ex["n_assistant_tokens"]))
    rows.sort(key=lambda x: x[2])
    for t, run, n, a in rows:
        print(f"{t:42s} {run:14s} total={n:6d} assistant={a:6d} ({a / n:.0%})")
    ns = [r[2] for r in rows]
    print(f"\n{len(ns)} 条；总 token p50={int(statistics.median(ns))} 最大={max(ns)}；"
          f"≤32768: {sum(n <= 32768 for n in ns)} 条，≤40960: {sum(n <= 40960 for n in ns)} 条，"
          f"≤65536: {sum(n <= 65536 for n in ns)} 条")


if __name__ == "__main__":
    main()
