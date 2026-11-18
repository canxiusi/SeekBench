#!/usr/bin/env python3
"""验证集损失：在留出题的强模型满分轨迹上，算模型输出部分的平均损失（只前向，不训练）。

同一份数据、同一套渲染（sft_render.py），对比底座与各 SFT 适配器：损失越低，说明模型越能在
“没训练过的题”上复现强模型的做法（先检索、怎么用检索结果）。比 12 条作答评估稳定，几分钟出结果。
超过 --max-seq-length 的样本跳过。

用法：python train/selfhost/sft_eval_loss.py --data <eval_reference.jsonl> [--adapter <dir>] [--name base]
输出一行 JSON：{name, n_samples, n_tokens, loss, per_sample:[...]}
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sft_render import build_example  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--adapter", default="")
    ap.add_argument("--name", default="base")
    ap.add_argument("--model", default="unsloth/Qwen3-32B-bnb-4bit")
    ap.add_argument("--max-seq-length", type=int, default=40960)
    ap.add_argument("--bf16-base", action="store_true")
    args = ap.parse_args()

    from unsloth import FastLanguageModel
    import torch

    model, tok = FastLanguageModel.from_pretrained(model_name=args.model, max_seq_length=args.max_seq_length,
                                                   load_in_4bit=not args.bf16_base, dtype=torch.bfloat16, use_exact_model_name=True)
    if args.adapter:
        from peft import PeftModel
        model = PeftModel.from_pretrained(model, args.adapter)
    FastLanguageModel.for_inference(model)
    model.eval()

    total_loss, total_tok, per = 0.0, 0, []
    for line in open(args.data, encoding="utf-8"):
        r = json.loads(line)
        ex = build_example(tok, r["messages"], r["tools"])
        if ex["n_tokens"] > args.max_seq_length:
            continue
        ids = torch.tensor([ex["input_ids"]], device=model.device)
        labels = torch.tensor([ex["labels"]], device=model.device)
        with torch.no_grad():
            out = model(input_ids=ids, labels=labels)
        n = ex["n_assistant_tokens"]
        total_loss += out.loss.item() * n
        total_tok += n
        per.append({"task": r["task_id"][6:], "run": r["run"], "tokens": n, "loss": round(out.loss.item(), 4)})
        torch.cuda.empty_cache()
    print(json.dumps({"name": args.name, "n_samples": len(per), "n_tokens": total_tok,
                      "loss": round(total_loss / max(total_tok, 1), 4), "per_sample": per}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
