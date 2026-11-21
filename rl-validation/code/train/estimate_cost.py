#!/usr/bin/env python3
"""用时与费用估算（开训前粗估；摸底跑完后用实测值替换默认参数再算一次）。

  python train/estimate_cost.py                      # 精简方案默认参数
  python train/estimate_cost.py --rollout-min 22 --final-ctx 80000 --turns 50   # 换成摸底实测值

默认参数的来源：
  rollout_min=15      单条 rollout 墙钟（排队除外）。依据：本基准 80 条历史作答轨迹的 agent 段
                      中位数 520s、p90 1505s（首末步时间戳之差），再加环境启动 + 判分约 5 分钟。被训模型速度未知，摸底后替换
  concurrency=3       RL 验证实跑时的 Harbor 并发上限（run_rollouts.py 的 MAX_PROJECT_CONTAINERS）
  turns=42            同一批历史轨迹的 agent 步数中位数
  final_ctx=64000     历史作答轨迹的中位长度（最长约 220K）
  completion=15000    每条 rollout 生成 token 总数（含推理）。没有实测，占位，摸底后替换
  signal_frac=0.6     落在「组内奖励不全相同」题组里、真正送训的 rollout 比例。摸底后替换
  cache_frac=0.8      多轮采样 prompt 命中前缀缓存的比例。经验估计，没有实测，摸底后替换
Tinker 单价（$/1M token）取自 https://tinker-docs.thinkingmachines.ai/tinker/models.json（2026-11-02），
  Qwen/Qwen3.6-35B-A3B:peft:262144：prefill 0.45 / cached 0.09 / sample 1.335 / train 2.14
租卡单价取自 https://www.runpod.io/pricing（2026-11-02）：A100 80GB $1.79/h，H100 PCIe 80GB $2.89/h，H100 SXM $3.99/h
"""
from __future__ import annotations

import argparse
import math


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", type=int, default=8)
    ap.add_argument("--group", type=int, default=4)
    ap.add_argument("--steps", type=int, default=50)
    ap.add_argument("--eval-every", type=int, default=5)
    ap.add_argument("--holdout", type=int, default=3)
    ap.add_argument("--eval-n", type=int, default=4)
    ap.add_argument("--probe-tasks", type=int, default=15)
    ap.add_argument("--probe-n", type=int, default=8)
    ap.add_argument("--rollout-min", type=float, default=15)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--turns", type=float, default=42)
    ap.add_argument("--final-ctx", type=float, default=64000)
    ap.add_argument("--completion", type=float, default=15000)
    ap.add_argument("--signal-frac", type=float, default=0.6)
    ap.add_argument("--cache-frac", type=float, default=0.8)
    ap.add_argument("--tinker-train-min", type=float, default=10, help="Tinker 上每步打分+训练墙钟（未实测）")
    ap.add_argument("--gpu-train-min", type=float, default=25, help="自建每步训练+换 LoRA 墙钟（未实测）")
    ap.add_argument("--price-prefill", type=float, default=0.45)
    ap.add_argument("--price-cached", type=float, default=0.09)
    ap.add_argument("--price-sample", type=float, default=1.335)
    ap.add_argument("--price-train", type=float, default=2.14)
    a = ap.parse_args()

    n_train = a.tasks * a.group
    n_eval_rounds = a.steps // a.eval_every + 1
    n_eval = n_eval_rounds * a.holdout * a.eval_n
    n_probe = a.probe_tasks * a.probe_n
    wall = lambda n: n * a.rollout_min / a.concurrency / 60  # noqa: E731  小时

    prompt_sum = a.turns * a.final_ctx / 2  # 上下文近似线性增长：各轮 prompt 之和 ≈ 轮数 x 最终长度 / 2
    samp = (prompt_sum * (a.cache_frac * a.price_cached + (1 - a.cache_frac) * a.price_prefill)
            + a.completion * a.price_sample) / 1e6
    samp_nocache = (prompt_sum * a.price_prefill + a.completion * a.price_sample) / 1e6
    n_trained = n_train * a.signal_frac
    tok_merged, tok_perturn = a.final_ctx, prompt_sum + a.completion
    tr = lambda tok: tok * (a.price_prefill + a.price_train) / 1e6  # noqa: E731  重算 q（prefill 价）+ 训练

    h_rollout = wall(n_train) * a.steps + wall(n_eval)
    h_tinker = h_rollout + a.steps * a.tinker_train_min / 60
    h_gpu = h_rollout + a.steps * a.gpu_train_min / 60

    print(f"精简方案：{a.tasks} 题 x {a.group} 次 x {a.steps} 步 = {n_train * a.steps} 条训练 rollout；"
          f"holdout {n_eval_rounds} 次 x {a.holdout * a.eval_n} = {n_eval} 条；摸底 {n_probe} 条")
    print(f"每步 rollout 墙钟 ≈ {wall(n_train):.2f} h（{n_train} 条 x {a.rollout_min:g} 分钟 / 并发 {a.concurrency}）")
    print(f"摸底墙钟 ≈ {wall(n_probe):.1f} h；训练总墙钟 ≈ Tinker {h_tinker:.0f} h（{h_tinker / 24:.1f} 天），"
          f"自建 {h_gpu:.0f} h（{h_gpu / 24:.1f} 天）")
    print()
    print("Tinker 费用（单条 rollout 采样 ${:.3f}，不命中缓存时 ${:.3f}）".format(samp, samp_nocache))
    for label, tok in (("A 序列能合并（每条 rollout 一条 datum）", tok_merged),
                       ("B 前缀断裂（每轮一条 datum）", tok_perturn)):
        per_step = n_train * samp + n_trained * tr(tok)
        total = a.steps * per_step + (n_eval + n_probe) * samp
        total_nc = a.steps * (n_train * samp_nocache + n_trained * tr(tok)) + (n_eval + n_probe) * samp_nocache
        print(f"  {label}: 每步 ${per_step:.1f}，合计 ${total:,.0f}（采样全不命中缓存 ${total_nc:,.0f}）")
    print()
    print("自建租卡费用（墙钟 x 卡数 x 单价；GPU 大部分时间在等 Harbor）")
    for name, price in (("A100 80GB $1.79", 1.79), ("H100 PCIe $2.89", 2.89), ("H100 SXM $3.99", 3.99)):
        cells = [f"{g} 卡 ${(h_gpu + wall(n_probe)) * g * price:,.0f}" for g in (1, 2, 4)]
        print(f"  {name}/卡时: " + "，".join(cells))


if __name__ == "__main__":
    main()
