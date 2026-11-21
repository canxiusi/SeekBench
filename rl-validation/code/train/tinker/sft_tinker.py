#!/usr/bin/env python3
"""Tinker 后端的 SFT 热身（LoRA + cross_entropy），产出 RL 阶段可直接当起点的权重。

  # 只看数据：渲染、掩码、超长丢弃、批次与费用，不建客户端、不花钱
  python train/tinker/sft_tinker.py --inspect --run-dir runs/sft-inspect

  # 全流程演练：真 tokenizer + 真 renderer + 真 tinker.types + 假 Tinker 客户端，不花钱、不连 Tinker
  python train/tinker/sft_tinker.py --dry-run --run-dir runs/dry-sft-tinker --epochs 2

  # 真跑（数据需自备，格式见 code/README.md「可选：SFT 热身」）
  python train/tinker/sft_tinker.py --run-dir runs/tinker-sft --epochs 3 --batch-size 2

什么时候用：摸底（train_tinker.py --probe）发现「有信号的 train 题少于 5 道、大部分是全错」，
即基座太弱、组内全 0 没有梯度 —— 推荐的处置办法就是先跑这一步，
再回去重新摸底，确认有信号的题变多了，才开 RL。

每一步（一步 = 一个优化器 batch = 一次 forward_backward + 一次 optim_step）：
  1.（每 --eval-every 步，**提交训练之前**）在 --holdout-file（默认 sft/holdout_reference.jsonl）上算 held-out NLL/BPB。
     必须在 forward_backward 之前发，算出来的才是「这一步之前的权重」—— 同 cookbook
     supervised/train.py:submit_batch 的注释「Trigger evaluations BEFORE submitting training
     operations so they snapshot pre-step weights」。
  2. forward_backward(datums, loss_fn="cross_entropy") + optim_step(AdamParams)
  3. 从 fwd 返回的 loss_fn_outputs["logprobs"] 算 train NLL / BPB（cookbook 的
     compute_mean_nll / compute_bpb，同 supervised/train.py:finish_batch）
  4. metrics.csv 记一行（phase=sft，与 RL 共用同一套列和同一张图：monitor/plot.py）
  5. 每 --save-every 步 save_state + 往 checkpoints.jsonl 追加一行（断点续跑）
  末步：save_weights_for_sampler + save_state，把路径写进 run_dir/sft_weights.json，
        并打印接着做 RL 的完整命令（见文件末尾「SFT -> RL 怎么衔接」）。

════════════════════════════════════════════════════════════════════════════
渲染、datum、loss 的出处（都在本机 tinker 0.36.0 + cookbook 6daabe08 上核对过）
════════════════════════════════════════════════════════════════════════════
渲染：复用 render.py 的 `seqs_from_messages`，它走的是 cookbook
    `build_supervised_example(conv, train_on_what=TrainOnWhat.ALL_ASSISTANT_MESSAGES)`，
    掩码只盖 assistant 生成的 token（tool 结果、user 题面、工具声明都是 0）。
    这正是 render.py 文件头「messages 路径」描述的那条路，和 RL 侧共用同一个函数，
    所以 SFT 与 RL 的 token/掩码口径一致，不会出现「热身时训的 token 和 RL 时训的 token 不是一套」。

datum：不自己拼 `Datum`，调 cookbook `supervised/common.py:datum_from_model_input_weights(
    model_input, weights, max_length=None, reduction=...)`。它负责两件容易写错的事：
      - 右移输入 / 左移目标（`create_rightshifted_model_input_and_leftshifted_targets`），
      - 填 `loss_fn_inputs={"weights", "target_tokens"}` 这两个 key（监督 loss 的 key 和 RL 的
        {"target_tokens","logprobs","advantages"} 不同，文档 tinker/losses）。
    `reduction`：默认 "mean"，把每条样本的权重归一化到和为 1（token-mean loss）。出处是
    common.py 里 compute_bpb 的 docstring：「reduction="mean", the SFT default, where a datum's
    weights sum to 1.0 instead of being 0/1」。对我们尤其要紧 —— 样本长度从 32K 到 114K
    不等（本项目的热身数据即如此），token-sum 会让长样本的梯度压过短样本。`--reduction none`
    可切回 token-sum。
    注意该 helper 的 `max_length` 是**截断**（从右边 pop chunk）。我们不用它：超长样本按
    train_tinker.py 的同一口径在构造 datum 之前整条丢弃（`--max-seq-tokens`，见下）。

loss：`forward_backward_async(data, loss_fn="cross_entropy")`，同 cookbook
    supervised/train.py:482。Adam 参数 beta1=0.9 / beta2=0.95 / eps=1e-8 取 cookbook
    supervised Config 的默认值（train.py Config docstring 的 adam_beta1/2/eps）。
    峰值 lr 1e-4 + linear 衰减也是该 Config 的默认（learning_rate 默认 1e-4、
    lr_schedule 默认 "linear"），衰减乘子直接调 cookbook
    `utils/lr_scheduling.py:compute_schedule_lr_multiplier(lr_schedule, step, total_steps)`。
    warmup 不在 cookbook 那个函数里（它没有 warmup 参数），本脚本自己做线性 warmup，
    默认比例 0.1 —— 这个 0.1 取自 ART 的 `art/utils/sft.py:create_sft_dataset_iterator`
    的 `warmup_ratio=0.1` 默认值（两套后端对齐，不是凭空取的）。

held-out loss（`--holdout-mode`）：
    sampler（默认）：save_weights_for_sampler 拿到本步权重，再用 cookbook
        `supervised/nll_evaluator.py:SamplerNLLEvaluator` 对 holdout datum 调
        `compute_logprobs_async` 打分。这是 cookbook 现在推荐的那条路（同文件里
        `NLLEvaluator` 上挂着 @deprecated：「Use TrainingClient.save_weights_and_get_
        sampling_client() with SamplerNLLEvaluator instead」）。按 prefill 价计费。
    forward：`forward_async(data, loss_fn="cross_entropy")`（SDK 0.36.0 有这个方法，
        inspect 核对过签名），一次调用拿到学习器侧的 logprob，不走采样器、不存权重。
        贵一些（价目表没有单列 forward，本脚本保守按 train 价记账，见 `est_cost`）。
    两种模式都用同样的 NLL/BPB 口径（compute_mean_nll / compute_bpb），曲线可直接比。
    off：不算 held-out（只有 13~17 条样本时，holdout NLL 是唯一能看出过拟合的信号，不建议关）。

超长样本（这是我们这批数据的真问题）：
    本项目的热身数据样本平均约 64K token、p90 108K / 最长 114K（字符数/3.5 估算），
    最长的作答轨迹可能到 220K。处理口径和 train_tinker.py 完全一致：
      - 超过 `--max-seq-tokens`（默认 262144，对应 `:peft:262144` 这个 256K 上下文版本）
        的样本**整条丢弃，不截断**。截断会把轨迹尾部（真正把题做对的那几步）切掉，
        留下的前半段是「查了一堆资料但没改完」，等于在教模型半途而废。
      - 一条样本自己就超过 `--max-batch-tokens` 时同样丢弃（否则它永远凑不出合法批次）。
      - 批次按 token 预算切：累加到 `--max-batch-tokens`（默认 131072）就封批，
        所以 `--batch-size` 是上限不是定额。64K 的样本实际上就是一条一批。
        ⚠ 单次 forward_backward 的 token 上限服务端没公开，`--max-batch-tokens` 是我们自己
        设的保守闸（128K = 两条中位长度样本）。开训后第一步要实测能开多大。
    丢弃的样本会按 task_id 打印出来并记进 metrics 的 n_dropped_too_long，不是静默跳过。

════════════════════════════════════════════════════════════════════════════
SFT -> RL 怎么衔接
════════════════════════════════════════════════════════════════════════════
本脚本结束时写 `<run-dir>/sft_weights.json`：
    {"state_path": "tinker://…/weights/sft-final", "sampler_path": "tinker://…/sampler_weights/…",
     "step": N, "base_model": "...", "lora_rank": 32, ...}
接着做 RL：把 state_path 传给 train_tinker.py 的 `--init-from-state`（本次一并加的参数）：

    python train/tinker/train_tinker.py --run-dir runs/tinker-lite \\
        --init-from-state "$(python -c 'import json;print(json.load(open("runs/tinker-sft/sft_weights.json"))["state_path"])')" \\
        --train-tasks <8 个 id> --group-size 4 --max-steps 50

train_tinker.py 走 `ServiceClient.create_training_client_from_state_async(path)` 装载
（**不带** _with_optimizer）：只继承权重，Adam 状态从零开始。理由：SFT 用的是 cross_entropy、
lr 1e-4 线性衰减到 0，RL 用的是 importance_sampling、lr 1e-5 恒定；把 SFT 末期那套
接近 0 的 lr 对应的二阶动量带进 RL，头几十步的更新幅度会被压掉。
（`--init-from-state` 只在 run-dir 还没有 checkpoints.jsonl 时生效；续跑时一律以存档为准。）
sampler_path 可以直接当 OpenAI 兼容端点的 model 名，用来在开 RL 之前先重新摸底一次
（`train_tinker.py --probe` 用的是第 0 步权重 = 基座，所以热身后要用这个 sampler 名单独跑一遍）。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

RL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RL_ROOT))

import torch  # noqa: E402  cookbook 的 datum helper 收 torch.Tensor 权重

import tinker  # noqa: E402  官方 SDK（uv pip install tinker）
from tinker_cookbook import model_info, renderers  # noqa: E402
from tinker_cookbook.supervised.common import (  # noqa: E402
    compute_bpb,
    compute_mean_nll,
    datum_from_model_input_weights,
)
from tinker_cookbook.supervised.nll_evaluator import SamplerNLLEvaluator  # noqa: E402
from tinker_cookbook.utils.lr_scheduling import compute_schedule_lr_multiplier  # noqa: E402

from monitor.metrics import MetricsCSV  # noqa: E402
from train.tinker.render import (  # noqa: E402
    BuildStats,
    merge_transitions,
    seqs_from_messages,
    transitions_from_messages,
)

# 价格（$/1M token）与 train_tinker.py 同源：https://tinker-docs.thinkingmachines.ai/tinker/models.json
# （2026-11-02 抓取，条目 "Qwen/Qwen3.6-35B-A3B:peft:262144"）。换模型时用 --price-* 覆盖。
PRICES = {"prefill": 0.45, "train": 2.14}

LOG_FILE: Path | None = None


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------------------------------------------------------------------------
def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("模型与优化")
    g.add_argument("--base-model", default="Qwen/Qwen3.6-35B-A3B:peft:262144",
                   help="Tinker ID；与 train_tinker.py 必须是同一个，否则热身出来的 LoRA 接不上")
    g.add_argument("--renderer", default="auto",
                   help="cookbook renderer 名；auto=qwen3_5_preserve_thinking（在推荐列表里时）否则列表第一个。"
                        "必须和 RL 阶段用同一个，否则两段训的 token 不是一套")
    g.add_argument("--lora-rank", type=int, default=32, help="与 train_tinker.py 的 --lora-rank 一致")
    g.add_argument("--learning-rate", type=float, default=1e-4,
                   help="峰值 lr。cookbook supervised Config 默认 1e-4（RL 那边是 1e-5，SFT 高一个量级是常规做法）")
    g.add_argument("--lr-schedule", default="linear", choices=["linear", "cosine", "constant"],
                   help="cookbook utils/lr_scheduling.compute_schedule_lr_multiplier 支持的三种；Config 默认 linear")
    g.add_argument("--warmup-ratio", type=float, default=0.1,
                   help="线性 warmup 占总步数的比例（cookbook 的衰减函数没有 warmup，本脚本自己做；"
                        "0.1 取自 ART art/utils/sft.py:create_sft_dataset_iterator 的默认值）")
    g.add_argument("--datum-source", default="per-turn", choices=["per-turn", "messages"],
                   help="per-turn=每条 assistant 消息单独建监督样本再按前缀合并（cookbook 在 renderer 不满足 "
                        "extension property 时要求的构造）；messages=整条对话一次 ALL_ASSISTANT_MESSAGES。"
                        "--inspect 会把两种口径的 datum 数/token 数并排打出来")
    g.add_argument("--reduction", default="mean", choices=["mean", "none"],
                   help="mean=每条样本权重归一化到和为 1（cookbook 说这是 SFT 默认）；none=token-sum")
    g.add_argument("--epochs", type=int, default=3, help="过几遍数据（样本只有十几条，热身一般 2~4 遍）")
    g.add_argument("--batch-size", type=int, default=2, help="每个优化器 batch 最多几条 datum（token 预算优先）")
    g.add_argument("--max-batch-tokens", type=int, default=131072,
                   help="单次 forward_backward 的 token 预算上限（服务端真实上限未公开，这是保守闸）")
    g.add_argument("--max-seq-tokens", type=int, default=262144, help="超过的样本整条丢弃（不截断），同 train_tinker.py")
    g.add_argument("--shuffle-seed", type=int, default=42, help="每个 epoch 用 seed+epoch 打乱（续跑要能复现同一顺序）")

    g = ap.add_argument_group("数据")
    g.add_argument("--train-file", type=Path, default=RL_ROOT / "sft" / "train.jsonl",
                   help="OpenAI chat 格式 JSONL，每行 {task_id, source, messages, tools}。条数随补采增加，不写死")
    g.add_argument("--holdout-file", type=Path, default=RL_ROOT / "sft" / "holdout_reference.jsonl")
    g.add_argument("--max-holdout", type=int, default=0, help=">0 时只取前 N 条 holdout 算 loss（省钱）")

    g = ap.add_argument_group("评估与存档")
    g.add_argument("--eval-every", type=int, default=-1,
                   help="每几步算一次 held-out loss；-1=自动（全程约 --eval-points 个点，数据变多时不会把评估费拉爆）；0=不算")
    g.add_argument("--eval-points", type=int, default=10, help="--eval-every=-1 时全程大致评估几次")
    g.add_argument("--holdout-mode", default="sampler", choices=["sampler", "forward", "off"])
    g.add_argument("--save-every", type=int, default=2, help="每几步 save_state（续跑粒度）")
    g.add_argument("--checkpoint-ttl-days", type=float, default=14, help="tinker 存档 TTL；存储 $0.10/GB/月")

    g = ap.add_argument_group("其他")
    g.add_argument("--run-dir", type=Path, required=True)
    for k, v in PRICES.items():
        g.add_argument(f"--price-{k}", type=float, default=v)
    g.add_argument("--api-key-env", default="TINKER_API_KEY")
    g.add_argument("--dry-run", action="store_true", help="假 Tinker 客户端（fake_tinker.py），真 tokenizer / renderer / 真 Datum")
    g.add_argument("--inspect", action="store_true",
                   help="只渲染数据并打印统计（条数、token、掩码、超长丢弃、批次划分、估算费用）后退出")
    return ap.parse_args(argv)


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------
@dataclass
class Sample:
    task_id: str
    source: str
    n_tokens: int
    n_action_tokens: int
    datum: object | None = None  # tinker.Datum


@dataclass
class LoadStats:
    n_rows: int = 0
    n_kept: int = 0
    n_too_long: int = 0
    n_no_action: int = 0
    dropped: list[str] = field(default_factory=list)
    tokens: list[int] = field(default_factory=list)
    action_tokens: list[int] = field(default_factory=list)
    build: BuildStats | None = None


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"{path} 不存在")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def file_fingerprint(path: Path) -> str:
    """数据文件指纹：续跑时数据变了（补采加了条数）就必须重新开跑，不能接着原来的步号。"""
    h = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    return f"{h}:{len(read_jsonl(path))}"


def render_seqs(args_source: str, renderer, row: dict, bst: BuildStats):
    """一行 JSONL -> 若干条 Seq（tokens + 掩码）。两种构造见文件头「datum 构造的两条路」。"""
    if args_source == "messages":
        # render.py 的 messages 路径：build_supervised_example(..., ALL_ASSISTANT_MESSAGES)，一条样本一条序列
        return seqs_from_messages(renderer, row["messages"], row.get("tools"), bst)
    # per-turn：每条 assistant 消息各建一次监督样本（LAST_ASSISTANT_MESSAGE），再按前缀合并
    return merge_transitions(transitions_from_messages(renderer, row["messages"], row.get("tools"), bst), bst)


def build_samples(args, renderer, rows: list[dict], st: LoadStats, with_datum: bool = True) -> list[Sample]:
    """每行 JSONL -> 一条或多条 Sample（含 tinker.Datum）。超长整条丢弃，不截断。"""
    out: list[Sample] = []
    bst = BuildStats()
    st.build = bst
    for row in rows:
        st.n_rows += 1
        tid = row.get("task_id", "?")
        seqs = render_seqs(args.datum_source, renderer, row, bst)
        for seq in seqs:
            n, n_act = len(seq.tokens), int(sum(seq.mask))
            if n_act == 0:
                st.n_no_action += 1
                st.dropped.append(f"{tid}/{row.get('source', '?')}: 掩码全 0（没有 assistant token）")
                continue
            limit = min(args.max_seq_tokens, args.max_batch_tokens)
            if n > limit:
                st.n_too_long += 1
                st.dropped.append(f"{tid}/{row.get('source', '?')}: {n} token > {limit}（max_seq={args.max_seq_tokens}, "
                                  f"max_batch={args.max_batch_tokens}），整条丢弃")
                continue
            datum = None
            if with_datum:
                datum = datum_from_model_input_weights(
                    tinker.ModelInput.from_ints(seq.tokens),
                    torch.tensor(seq.mask, dtype=torch.float32),
                    max_length=None,            # 截断口径不用它，超长已在上面丢掉
                    reduction=args.reduction,
                )
            st.n_kept += 1
            st.tokens.append(n)
            st.action_tokens.append(n_act)
            out.append(Sample(task_id=tid, source=row.get("source", "?"), n_tokens=n,
                              n_action_tokens=n_act, datum=datum))
    return out


def plan_batches(samples: list[Sample], order: list[int], batch_size: int, max_tokens: int) -> list[list[int]]:
    """按 token 预算切批：累加到 max_tokens 或凑满 batch_size 就封批。"""
    batches: list[list[int]] = []
    cur: list[int] = []
    cur_tok = 0
    for i in order:
        n = samples[i].n_tokens
        if cur and (cur_tok + n > max_tokens or len(cur) >= batch_size):
            batches.append(cur)
            cur, cur_tok = [], 0
        cur.append(i)
        cur_tok += n
    if cur:
        batches.append(cur)
    return batches


def epoch_order(n: int, epoch: int, seed: int) -> list[int]:
    idx = list(range(n))
    random.Random(seed + epoch).shuffle(idx)
    return idx


def all_batches(samples: list[Sample], args) -> list[tuple[int, list[int]]]:
    """[(epoch, [sample 下标...]), ...]，顺序由 shuffle_seed 决定，续跑时可复现。"""
    out = []
    for ep in range(args.epochs):
        for b in plan_batches(samples, epoch_order(len(samples), ep, args.shuffle_seed),
                              args.batch_size, args.max_batch_tokens):
            out.append((ep, b))
    return out


def lr_at(args, step: int, total: int) -> float:
    warmup = int(total * args.warmup_ratio)
    if warmup > 0 and step < warmup:
        return args.learning_rate * (step + 1) / warmup
    decay_step, decay_total = step - warmup, max(total - warmup, 1)
    return args.learning_rate * compute_schedule_lr_multiplier(args.lr_schedule, decay_step, decay_total)


# ---------------------------------------------------------------------------
def nll_from_forward(fwd_out, datums, tokenizer) -> dict[str, float]:
    """同 cookbook supervised/train.py:finish_batch 的算法。"""
    logprobs = [x["logprobs"] for x in fwd_out.loss_fn_outputs]
    weights = [d.loss_fn_inputs["weights"] for d in datums]
    out = {"train_nll": compute_mean_nll(logprobs, weights)}
    if datums and "target_tokens" in datums[0].loss_fn_inputs:
        targets = [d.loss_fn_inputs["target_tokens"] for d in datums]
        out["train_bpb"] = compute_bpb(logprobs, weights, targets, tokenizer)
    return out


async def eval_holdout(args, tc, datums, tokenizer, step: int, ttl) -> tuple[dict[str, float], str | None]:
    """返回 ({holdout_nll, holdout_bpb}, 用到的 sampler 路径或 None)。"""
    if not datums or args.holdout_mode == "off":
        return {}, None
    if args.holdout_mode == "forward":
        # SDK 0.36.0: forward_async(data, loss_fn, loss_fn_config=None) -> APIFuture[ForwardBackwardOutput]
        fut = await tc.forward_async(datums, loss_fn="cross_entropy")
        res = await fut.result_async()
        logprobs = [x["logprobs"] for x in res.loss_fn_outputs]
        weights = [d.loss_fn_inputs["weights"] for d in datums]
        m = {"holdout_nll": compute_mean_nll(logprobs, weights)}
        targets = [d.loss_fn_inputs["target_tokens"] for d in datums]
        m["holdout_bpb"] = compute_bpb(logprobs, weights, targets, tokenizer)
        return m, None
    # sampler 模式（cookbook 推荐）：存一份采样权重，用 SamplerNLLEvaluator 打分
    fut = await tc.save_weights_for_sampler_async(f"sft-eval-{step:04d}", ttl_seconds=ttl)
    sampler = (await fut.result_async()).path
    ev = SamplerNLLEvaluator(datums, name="holdout", tokenizer=tokenizer)
    raw = await ev(tc.create_sampling_client(sampler))
    return {"holdout_nll": raw.get("holdout/nll"), "holdout_bpb": raw.get("holdout/bpb")}, sampler


def est_cost(args, train_tokens: int, eval_tokens: int) -> float:
    """SFT 费用：训练 token 按 train 价；held-out 打分 sampler 模式按 prefill 价，
    forward 模式价目表没单列，保守按 train 价记。"""
    eval_price = args.price_prefill if args.holdout_mode == "sampler" else args.price_train
    return (train_tokens * args.price_train + eval_tokens * eval_price) / 1e6


def pct(xs: list[int], q: float) -> int:
    if not xs:
        return 0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


# ---------------------------------------------------------------------------
async def run(args) -> None:
    global LOG_FILE
    run_dir = args.run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    LOG_FILE = run_dir / "sft.log"
    (run_dir / "config.json").write_text(json.dumps({k: str(v) if isinstance(v, Path) else v
                                                     for k, v in vars(args).items()}, ensure_ascii=False, indent=2))

    # ---- tokenizer / renderer（dry-run 和 inspect 也走真的，掩码必须是真的）------------
    if args.dry_run or args.inspect:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from tinker_cookbook.tokenizer_utils import get_tokenizer
    hf_name = args.base_model.split(":")[0]
    tokenizer = get_tokenizer(hf_name)
    rec = model_info.get_recommended_renderer_names(args.base_model)
    rname = args.renderer if args.renderer != "auto" else (
        "qwen3_5_preserve_thinking" if "qwen3_5_preserve_thinking" in rec else rec[0])
    renderer = renderers.get_renderer(rname, tokenizer)
    log(f"renderer={rname}（推荐列表 {rec}），tokenizer={hf_name}")

    # ---- 数据 ------------------------------------------------------------------
    tr_rows = read_jsonl(args.train_file)
    ho_rows = read_jsonl(args.holdout_file)
    if args.max_holdout:
        ho_rows = ho_rows[: args.max_holdout]
    tst, hst = LoadStats(), LoadStats()
    samples = build_samples(args, renderer, tr_rows, tst, with_datum=not args.inspect)
    ho_samples = build_samples(args, renderer, ho_rows, hst, with_datum=not args.inspect) if args.eval_every else []
    for d in tst.dropped + hst.dropped:
        log(f"  [丢弃] {d}")
    log(f"train: {tst.n_rows} 行 -> {tst.n_kept} 条可训（超长丢 {tst.n_too_long}，无 assistant token 丢 {tst.n_no_action}）；"
        f"token p50={pct(tst.tokens, 0.5)} p90={pct(tst.tokens, 0.9)} max={max(tst.tokens or [0])}，"
        f"合计 {sum(tst.tokens)}（其中生成 {sum(tst.action_tokens)}）")
    log(f"holdout: {hst.n_rows} 行 -> {hst.n_kept} 条，合计 {sum(hst.tokens)} token")
    if not samples:
        raise SystemExit("没有可训练的样本")

    batches = all_batches(samples, args)
    total = len(batches)
    if args.eval_every < 0:  # 自动：全程约 --eval-points 次
        args.eval_every = max(1, math.ceil(total / max(args.eval_points, 1)))
        log(f"--eval-every 自动取 {args.eval_every}（{total} 步 / 约 {args.eval_points} 个评估点）")
    tr_tok_total = sum(samples[i].n_tokens for _, b in batches for i in b)
    n_evals = (total // args.eval_every + 1) if args.eval_every else 0
    ev_tok = sum(s.n_tokens for s in ho_samples) * n_evals
    log(f"计划：{args.epochs} epoch x {tst.n_kept} 条 -> {total} 个优化器 batch"
        f"（每批 <= {args.batch_size} 条 / {args.max_batch_tokens} token），"
        f"训练 token {tr_tok_total}；held-out 评估 {n_evals} 次 x {sum(hst.tokens)} token")
    log(f"估算费用：${est_cost(args, tr_tok_total, ev_tok):.2f}"
        f"（train ${tr_tok_total * args.price_train / 1e6:.2f} + 评估 ${est_cost(args, 0, ev_tok):.2f}）")

    if args.inspect:
        sizes = [len(b) for b in [bb for _, bb in batches]]
        log(f"批次大小分布：{sorted(set(sizes))}（{len(sizes)} 批）；"
            f"每批 token max={max(sum(samples[i].n_tokens for i in b) for _, b in batches)}")
        bst = tst.build
        log(f"构造统计（--datum-source {args.datum_source}）：序列 {bst.n_seqs} 条，"
            f"逐轮样本 {bst.n_requests} 个，前缀断裂 {bst.n_prefix_breaks} 次，"
            f"ob 不是前缀而跳过 {bst.n_action_mismatch} 轮")
        # 两种口径并排比：per-turn 更正确（见文件头），messages 更省。断裂为 0 时两者等价。
        log("两种 datum 构造口径对比（同一批数据、同一个 renderer）：")
        for src in ("messages", "per-turn"):
            st2 = LoadStats()
            s2 = build_samples(argparse.Namespace(**{**vars(args), "datum_source": src}),
                               renderer, tr_rows, st2, with_datum=False)
            tok = sum(s.n_tokens for s in s2)
            log(f"  {src:9s}: {len(s2):3d} 条 datum，{tok:9d} token（生成 {sum(s.n_action_tokens for s in s2)}），"
                f"超长丢 {st2.n_too_long}，前缀断裂 {st2.build.n_prefix_breaks}，"
                f"一个 epoch 训练费 ${tok * args.price_train / 1e6:.2f}")
        log("inspect 结束（没有建任何客户端，没有花钱）。")
        return

    # ---- 客户端 / 续跑 ----------------------------------------------------------
    fp = file_fingerprint(args.train_file)
    if args.dry_run:
        from train.tinker.fake_tinker import FakeServiceClient
        service = FakeServiceClient(tokenizer=tokenizer)
        os.environ.setdefault(args.api_key_env, "dry-run-not-a-key")
    else:
        if not os.environ.get(args.api_key_env):
            raise SystemExit(f"{args.api_key_env} 未设置")
        service = tinker.ServiceClient()

    ckpt_file = run_dir / "checkpoints.jsonl"
    start = 0
    if ckpt_file.exists() and ckpt_file.read_text().strip():
        last = json.loads(ckpt_file.read_text().strip().splitlines()[-1])
        if last.get("data_fingerprint") not in (None, fp):
            raise SystemExit(
                f"{args.train_file} 变了（存档记的是 {last.get('data_fingerprint')}，现在是 {fp}）。"
                "SFT 的批次顺序由数据决定，数据变了不能接着原步号跑：换一个 --run-dir 重新开始。")
        start = int(last["step"])
        # 文档 tinker/api-reference/serviceclient：from_state_with_optimizer 恢复权重 + Adam 状态
        tc = await service.create_training_client_from_state_with_optimizer_async(last["state_path"])
        log(f"续跑：从 {last['state_path']} 恢复（已完成 {start}/{total} 步）")
    else:
        tc = await service.create_lora_training_client_async(base_model=args.base_model, rank=args.lora_rank)

    ho_datums = [s.datum for s in ho_samples]
    metrics = MetricsCSV(run_dir / "metrics.csv")
    cum_cost = metrics.cum_cost() if start else 0.0
    cum_tok = 0
    ttl = int(args.checkpoint_ttl_days * 86400) if args.checkpoint_ttl_days else None

    for step in range(start, total):
        t_step = time.time()
        epoch, idxs = batches[step]
        datums = [samples[i].datum for i in idxs]
        n_tok = sum(samples[i].n_tokens for i in idxs)
        lr = lr_at(args, step, total)
        row: dict = {"phase": "sft", "step": step, "epoch": epoch, "lr": lr, "n_datums": len(datums),
                     "train_tokens": n_tok, "action_tokens": sum(samples[i].n_action_tokens for i in idxs),
                     "n_dropped_too_long": tst.n_too_long}
        ev_tok_step = 0

        # 评估必须在 forward_backward 之前（见文件头第 1 步）
        if args.eval_every and ho_datums and (step % args.eval_every == 0 or step == total - 1):
            hm, sampler = await eval_holdout(args, tc, ho_datums, tokenizer, step, ttl)
            row.update(hm)
            if sampler:
                row["sampler"] = sampler
            ev_tok_step = sum(s.n_tokens for s in ho_samples)
            log(f"[step {step}/{total}] held-out nll={row.get('holdout_nll')} bpb={row.get('holdout_bpb')}")

        fwd_fut = await tc.forward_backward_async(datums, loss_fn="cross_entropy")
        opt_fut = await tc.optim_step_async(tinker.AdamParams(learning_rate=lr, beta1=0.9, beta2=0.95, eps=1e-8))
        fwd = await fwd_fut.result_async()
        await opt_fut.result_async()
        row["loss"] = (fwd.metrics or {}).get("loss:sum")
        row.update(nll_from_forward(fwd, datums, tokenizer))
        cum_tok += n_tok
        row["cum_train_tokens"] = cum_tok
        cost = est_cost(args, n_tok, ev_tok_step)
        cum_cost += cost
        row.update(est_cost_usd=cost, cum_cost_usd=cum_cost, step_s=time.time() - t_step,
                   train_s=time.time() - t_step)
        metrics.append(row)
        log(f"[step {step}/{total}] epoch={epoch} lr={lr:.2e} {len(datums)} 条 {n_tok} token "
            f"train_nll={row.get('train_nll'):.4f} bpb={row.get('train_bpb')}")

        done = step + 1
        if done % args.save_every == 0 or done == total:
            fut = await tc.save_state_async(f"sft-state-{done:04d}", ttl_seconds=ttl)
            path = (await fut.result_async()).path
            with open(ckpt_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"step": done, "state_path": path, "data_fingerprint": fp,
                                    "time": time.strftime("%F %T")}) + "\n")

    # ---- 末次评估：最后一次参数更新之后的权重（循环里的评估都是更新之前的）------------------
    if args.eval_every and ho_datums:
        hm, sampler = await eval_holdout(args, tc, ho_datums, tokenizer, total, ttl)
        ev_tok = sum(s.n_tokens for s in ho_samples)
        cost = est_cost(args, 0, ev_tok)
        cum_cost += cost
        row = {"phase": "sft", "step": total, "epoch": args.epochs - 1, **hm,
               "cum_train_tokens": cum_tok, "est_cost_usd": cost, "cum_cost_usd": cum_cost}
        if sampler:
            row["sampler"] = sampler
        metrics.append(row)
        log(f"[step {total}/{total}] 训完 held-out nll={hm.get('holdout_nll')} bpb={hm.get('holdout_bpb')}")

    # ---- 收尾：产出 RL 起点 ------------------------------------------------------
    fut = await tc.save_state_async("sft-final", ttl_seconds=None if args.checkpoint_ttl_days == 0 else ttl)
    state_path = (await fut.result_async()).path
    fut = await tc.save_weights_for_sampler_async("sft-final", ttl_seconds=ttl)
    sampler_path = (await fut.result_async()).path
    out = {"state_path": state_path, "sampler_path": sampler_path, "step": total, "epochs": args.epochs,
           "base_model": args.base_model, "lora_rank": args.lora_rank, "renderer": rname,
           "reduction": args.reduction, "learning_rate": args.learning_rate,
           "train_file": str(args.train_file), "data_fingerprint": fp,
           "n_train_samples": tst.n_kept, "train_tokens_total": tr_tok_total,
           "est_cost_usd": cum_cost, "time": time.strftime("%F %T")}
    (run_dir / "sft_weights.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
    log(f"完成 {total} 步，估算费用 ${cum_cost:.2f}。权重清单：{run_dir / 'sft_weights.json'}")
    log(f"画图：python monitor/plot.py {run_dir / 'metrics.csv'}")
    log("接着做 RL（先用热身后的 sampler 重新摸底）：")
    log(f"  python train/tinker/train_tinker.py --run-dir runs/tinker-lite --init-from-state {state_path} ...")


def main(argv=None) -> None:
    args = parse_args(argv)
    if args.epochs < 1:
        raise SystemExit("--epochs 至少 1")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
