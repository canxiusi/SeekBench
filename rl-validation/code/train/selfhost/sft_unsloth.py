#!/usr/bin/env python3
"""单卡 QLoRA SFT：把强模型的检索作答轨迹教给 32B（Unsloth + transformers Trainer）。

数据：自备的 train.jsonl，每行 {"messages": [...], "tools": [...]}（OpenAI chat 格式 + 推理时真实的工具定义），
      可由 run_rollouts.py 的 messages.json 整理得到。本仓库不附带 SFT 数据。
渲染：train/selfhost/sft_render.py —— 模型自带 chat template 整段渲染，只在模型输出上算 loss。
超长：超过 --max-seq-length 的样本从末尾成轮删消息，直到装得下、且最后一条是模型输出；
      要教的“不确定就先检索”发生在作答前段，截掉结尾影响很小。删到不剩模型输出的样本丢弃。
产出：<out>/adapter（PEFT 格式，vLLM 可直接 --lora-modules 挂载）、<out>/train_log.jsonl、<out>/data_stats.json

用法（GPU 机）：
  python train/selfhost/sft_unsloth.py --data <train.jsonl> \\
      --out runs/sft-<name>
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sft_render import build_example  # noqa: E402


def fit_example(tok, messages: list, tools: list, max_len: int) -> tuple[dict | None, int]:
    """返回 (样本, 删掉的消息数)。"""
    msgs = list(messages)
    dropped = 0
    while True:
        ex = build_example(tok, msgs, tools)
        if ex["n_tokens"] <= max_len:
            return (ex if ex["n_assistant_tokens"] else None), dropped
        msgs.pop()
        dropped += 1
        while msgs and msgs[-1]["role"] != "assistant":
            msgs.pop()
            dropped += 1
        if not any(m["role"] == "assistant" for m in msgs):
            return None, dropped


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--model", default="unsloth/Qwen3-32B-bnb-4bit")
    ap.add_argument("--bf16-base", action="store_true", help="底座不量化（bf16 LoRA），用于 14B 这类放得下的模型")
    ap.add_argument("--max-seq-length", type=int, default=40960)
    ap.add_argument("--lora-rank", type=int, default=32)
    ap.add_argument("--lora-alpha", type=int, default=64)
    ap.add_argument("--epochs", type=float, default=3)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--grad-accum", type=int, default=4)
    ap.add_argument("--seed", type=int, default=3407)
    ap.add_argument("--drop-overlong", action="store_true",
                    help="超过 --max-seq-length 的样本整条丢弃，不从末尾截断（第一版截断样本教会了模型“绕圈子不收尾”）")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    from unsloth import FastLanguageModel  # 必须先于 transformers 导入
    import torch
    from datasets import Dataset
    from transformers import Trainer, TrainerCallback, TrainingArguments

    model, tok = FastLanguageModel.from_pretrained(
        model_name=args.model, max_seq_length=args.max_seq_length, load_in_4bit=not args.bf16_base,
        dtype=torch.bfloat16, use_exact_model_name=True)
    model = FastLanguageModel.get_peft_model(
        model, r=args.lora_rank, lora_alpha=args.lora_alpha, lora_dropout=0, bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        use_gradient_checkpointing="unsloth", random_state=args.seed)

    rows, stats = [], []
    for line in open(args.data, encoding="utf-8"):
        r = json.loads(line)
        if args.drop_overlong:
            ex = build_example(tok, r["messages"], r["tools"])
            ex, dropped = (ex, 0) if ex["n_tokens"] <= args.max_seq_length else (None, -1)
        else:
            ex, dropped = fit_example(tok, r["messages"], r["tools"], args.max_seq_length)
        stats.append({"task": r["task_id"], "run": r["run"], "kept": ex is not None, "dropped_messages": dropped,
                      "n_tokens": ex["n_tokens"] if ex else None,
                      "n_assistant_tokens": ex["n_assistant_tokens"] if ex else None})
        if ex:
            rows.append({"input_ids": ex["input_ids"], "labels": ex["labels"],
                         "attention_mask": [1] * len(ex["input_ids"])})
    (args.out / "data_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"样本 {len(rows)}/{len(stats)}，截断 {sum(1 for s in stats if s['dropped_messages'] > 0)} 条，超长丢弃 {sum(1 for s in stats if s['dropped_messages'] < 0)} 条，"
          f"模型输出 token 合计 {sum(s['n_assistant_tokens'] or 0 for s in stats)}", flush=True)

    log_path = args.out / "train_log.jsonl"

    swan = None
    try:  # 看板只是旁路，起不来不影响训练；本地模式写 <out>/swanlog，用 swanlab watch 看
        import swanlab
        swan = swanlab.init(project="websearch-sft", experiment_name=args.out.name, mode="local",
                            logdir=str(args.out / "swanlog"), config={k: str(v) for k, v in vars(args).items()})
        swan.log({"data/n_samples": len(rows), "data/n_truncated": sum(1 for s in stats if s["dropped_messages"]),
                  "data/assistant_tokens_k": sum(s["n_assistant_tokens"] or 0 for s in stats) / 1000}, step=0)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] SwanLab 没起来：{type(e).__name__}: {e}", flush=True)

    class LogCB(TrainerCallback):
        def on_log(self, a, state, control, logs=None, **kw):
            if logs:
                with open(log_path, "a") as f:
                    f.write(json.dumps({"step": state.global_step, "epoch": state.epoch, "time": time.time(), **logs}) + "\n")
                if swan is not None:
                    swan.log({f"train/{k}": v for k, v in logs.items() if isinstance(v, (int, float))},
                             step=state.global_step)

    trainer = Trainer(
        model=model,
        train_dataset=Dataset.from_list(rows),
        data_collator=lambda b: {k: torch.tensor([x[k] for x in b]) for k in ("input_ids", "labels", "attention_mask")},
        args=TrainingArguments(
            output_dir=str(args.out / "trainer"), per_device_train_batch_size=1,
            gradient_accumulation_steps=args.grad_accum, num_train_epochs=args.epochs, learning_rate=args.lr,
            lr_scheduler_type="cosine", warmup_ratio=0.1, weight_decay=0.0, max_grad_norm=1.0,
            logging_steps=1, save_strategy="no", bf16=True, optim="adamw_8bit", seed=args.seed,
            report_to="none", remove_unused_columns=False, dataloader_num_workers=0),
        callbacks=[LogCB()],
    )
    trainer.train()
    model.save_pretrained(str(args.out / "adapter"))
    tok.save_pretrained(str(args.out / "adapter"))
    print("SFT_DONE", args.out / "adapter", flush=True)


if __name__ == "__main__":
    main()
