#!/usr/bin/env python3
"""Tinker 后端的 GRPO + LoRA 训练循环（rollout 由 runner/run_rollouts.py 在 Harbor 里跑）。

  # 全流程演练：模拟 rollout + 假 Tinker 客户端，不花钱、不连 Harbor 与 Tinker
  python train/tinker/train_tinker.py --dry-run --run-dir runs/dry-tinker --max-steps 6

  # 真跑（见 code/README.md「Tinker 后端」）
  python train/tinker/train_tinker.py --run-dir runs/tinker-lite --train-tasks <8 个 id> --group-size 4 --max-steps 50

每一步：
  1. save_weights_for_sampler -> tinker://…/sampler_weights/step-XXXX
  2. （每 --eval-every 步）holdout 只评估：run_rollouts --tasks <holdout>，不训练
  3. run_rollouts --base-url <Tinker OpenAI 兼容地址> --model <上面的 tinker:// 路径>
  4. 读 rollouts.jsonl，剔除 env_error（reward=null），按题分组算组内优势（均值中心化）
  5. 用 cookbook renderer 把消息渲染成 token，只在 assistant 生成的 token 上训练（render.py）
  6. 用同一份 sampler 权重给这些 token 重算采样 logprob（见下方「logprob 不一致」）
  7. forward_backward(loss_fn=importance_sampling) + optim_step
  8. metrics.csv 记一行；每 --save-every 步 save_state 以便断点续跑

────────────────────────────────────────────────────────────────────────────
采样 logprob 与训练时重算的 logprob 不一致，怎么处理（出处都在本文件注释里标了）
────────────────────────────────────────────────────────────────────────────
Tinker 文档 tinker/losses/importance-sampling：学习器 p 和采样器 q 会因为非确定性等原因不同，
直接用 E_{x~q}[A] 有偏，所以 RL loss 用 p/q 做重要性采样修正，q 由调用方以 loss_fn_inputs["logprobs"]
传入（「sampling_logprobs is from the sampler, recorded during sampling as a correction term」）。
cookbook 同步 RL 的默认 loss 就是 importance_sampling（rl/train.py: Config.loss_fn 默认值；
文档 tutorials/advanced/rl-hyperparams 汇总表 loss_fn 默认 importance_sampling）。

我们的特殊情况：rollout 走 OpenAI 兼容端点（文档 tinker/compatible-apis/openai），拿回的是文本，
没有逐 token 的采样 logprob，也拿不到 StableReinforce 需要的 sequence_id（那要求用原生
SamplingClient 且 record_stability_info=True 采样，文档 tinker/losses/stable-reinforce）。
做法：先把消息渲染成 token，再用「本步采样所用的同一份 sampler 权重」调用
SamplingClient.compute_logprobs_async 给这串 token 打分，作为 q 传入。cookbook 的
rl/metrics.py:score_sequences 就是用 sampling client + include_prompt_logprobs 给序列打分
（compute_logprobs 是它的简写，见文档 tinker/sdk-cheatsheet「Compute log-probabilities」，
该页注明这一操作「Used for scoring in RL (comparing the training policy against the sampling policy)」）。
这样 p/q 只剩采样器与学习器之间的数值差，importance_sampling 正是为此设计的；同时按 cookbook
rl/metrics.py:compute_kl_sample_train 记录 kl_sample_train_v1/v2 监控它——这两个数明显偏离 0
说明渲染出来的 token 不是端点真正采样的 token（先跑 check_render.py 核对），而不是正常的数值噪声。
也可以切 --loss-fn ppo（文档 tinker/losses/ppo，裁剪比率，Tinker 固定 0.2）或 cispo。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path

RL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RL_ROOT))

import tinker  # noqa: E402  官方 SDK（uv pip install tinker）
from tinker import types  # noqa: E402
from tinker_cookbook import model_info, renderers  # noqa: E402

from monitor.alerts import check_alerts  # noqa: E402
from monitor.metrics import MetricsCSV, read_metrics, rollout_metrics  # noqa: E402
from train.common.rollouts import compute_advantages, load_rollouts  # noqa: E402
from train.common.runner import RolloutRunner, RunnerConfig  # noqa: E402
from train.common.tasks import check_disjoint, load_manifest, resolve_tasks  # noqa: E402
from train.tinker.render import BuildStats, Seq, merge_transitions, seqs_from_messages, transitions_from_capture  # noqa: E402

# 文档 tinker/compatible-apis/openai「Set the base URL … to: …」
TINKER_OAI_BASE_URL = "https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1"
# 价格（$/1M token）取自 https://tinker-docs.thinkingmachines.ai/tinker/models.json，2026-11-02 抓取，
# 条目 "Qwen/Qwen3.6-35B-A3B:peft:262144"。换模型时用 --price-* 覆盖。
PRICES = {"prefill": 0.45, "cached_prefill": 0.09, "sample": 1.335, "train": 2.14}


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


LOG_FILE: Path | None = None


# ---------------------------------------------------------------------------
def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("模型与优化")
    g.add_argument("--base-model", default="Qwen/Qwen3.6-35B-A3B:peft:262144",
                   help="Tinker ID；:peft:262144 = 256K 上下文版本（文档 models_and_pricing）")
    g.add_argument("--renderer", default="auto",
                   help="cookbook renderer 名；auto=qwen3_5_preserve_thinking（若该模型推荐列表里有）否则推荐列表第一个。"
                        "开训前用 check_render.py 在真实数据上确认")
    g.add_argument("--lora-rank", type=int, default=32)
    g.add_argument("--learning-rate", type=float, default=1e-5,
                   help="文档 tutorials/advanced/rl-hyperparams：Start with learning_rate=1e-5, group_size=4")
    g.add_argument("--loss-fn", default="importance_sampling", choices=["importance_sampling", "ppo", "cispo"])
    g.add_argument("--loss-fn-config", default=None, help='JSON，如 ppo: {"clip_low_threshold":0.8,"clip_high_threshold":1.2}')
    g.add_argument("--adv-norm", default="none", choices=["none", "std"])
    g.add_argument("--kl-penalty-coef", type=float, default=0.0,
                   help=">0 时按 cookbook rl/metrics.py:incorporate_kl_penalty 对基座模型加 KL 惩罚（多一次打分费用）")
    g.add_argument("--max-seq-tokens", type=int, default=262144, help="超过的 datum 丢弃（不截断）")
    g.add_argument("--init-from-state", default="",
                   help="从 SFT 热身的存档开始 RL：填 sft_tinker.py 产出的 sft_weights.json 里的 state_path "
                        "（tinker://…/weights/sft-final）。只继承权重、Adam 状态从零开始（走 "
                        "create_training_client_from_state_async，不带 _with_optimizer：SFT 末期 lr 已衰减到接近 0，"
                        "把那套二阶动量带进 RL 会压掉头几十步的更新）。run-dir 里已有 checkpoints.jsonl 时本参数被忽略。")
    g.add_argument("--datum-source", default="auto", choices=["auto", "capture", "messages"])
    g.add_argument("--score-concurrency", type=int, default=8)

    g = ap.add_argument_group("任务与步数")
    g.add_argument("--manifest", type=Path, default=RL_ROOT / "manifest.json")
    g.add_argument("--train-tasks", default="train", help="train | 逗号分隔 task_id")
    g.add_argument("--holdout-tasks", default="holdout")
    g.add_argument("--group-size", type=int, default=4, help="每题每步采样次数（GRPO 组大小）")
    g.add_argument("--max-steps", type=int, default=50)
    g.add_argument("--eval-every", type=int, default=5, help="每几步跑一次 holdout（第 0 步和最后也跑）；0=不跑")
    g.add_argument("--eval-n-per-task", type=int, default=4)
    g.add_argument("--save-every", type=int, default=1, help="每几步 save_state（续跑粒度）")
    g.add_argument("--checkpoint-ttl-days", type=float, default=14, help="tinker 存档的 TTL；存储 $0.10/GB/月")

    g = ap.add_argument_group("rollout 执行器")
    g.add_argument("--runner", default="local", choices=["local", "ssh"])
    g.add_argument("--api-key-env", default="TINKER_API_KEY")
    g.add_argument("--oai-base-url", default=TINKER_OAI_BASE_URL)
    g.add_argument("--concurrency", type=int, default=3)
    g.add_argument("--search", default="on", choices=["on", "off"])
    g.add_argument("--runner-extra", default="", help="原样追加给 run_rollouts.py 的参数，如 '--context-limit 262144'")
    g.add_argument("--remote-host", default="")
    g.add_argument("--remote-port", type=int, default=0, help="0=用 ~/.ssh/config 别名里的端口")
    g.add_argument("--remote-sshpass", action="store_true")
    g.add_argument("--remote-root", default="", help="--runner ssh/http 必填：Harbor 主机上 rl-validation/code/ 的绝对路径")
    g.add_argument("--remote-env-file", default="")

    g = ap.add_argument_group("其他")
    g.add_argument("--run-dir", type=Path, required=True)
    g.add_argument("--assumed-cache-frac", type=float, default=0.8,
                   help="估算费用时假设多轮采样的 prompt 有多少比例命中前缀缓存；命中部分按 cached_prefill 计价"
                        "（文档 models_and_pricing：cached prefill 80%% off）")
    for k, v in PRICES.items():
        g.add_argument(f"--price-{k.replace('_', '-')}", type=float, default=v)
    g.add_argument("--dry-run", action="store_true", help="模拟 rollout + 假 Tinker 客户端，走通整条循环")
    g.add_argument("--probe", type=int, default=0, metavar="N",
                   help="摸底：用基座（第 0 步、未训练的 LoRA）把 train+holdout 每题跑 N 次，出报告后退出，不训练")
    return ap.parse_args(argv)


# ---------------------------------------------------------------------------
def pick_renderer_name(args) -> str:
    if args.renderer != "auto":
        return args.renderer
    rec = model_info.get_recommended_renderer_names(args.base_model)
    return "qwen3_5_preserve_thinking" if "qwen3_5_preserve_thinking" in rec else rec[0]


def build_seqs(renderer, ro, source: str, st: BuildStats) -> list[Seq]:
    if source in ("auto", "capture"):
        reqs = ro.main_chain_requests()
        if reqs:
            return merge_transitions(transitions_from_capture(renderer, reqs, st), st)
        if source == "capture":
            raise RuntimeError(f"{ro.task_id}#{ro.attempt} 没有 capture.jsonl（run_rollouts 需 --capture on）")
    doc = ro.load_messages_doc()
    return seqs_from_messages(renderer, doc["messages"], doc.get("tools"), st)


async def make_datums(args, renderer, sampling_client, base_client, adv_pairs):
    """返回 (datums, masks, stats)。masks 只在本地用于算 KL，不发给服务器
    （文档 tinker/losses：RL loss 只接受 target_tokens/logprobs/advantages，多带 key 会被拒）。"""
    st = BuildStats()
    items: list[tuple[Seq, float]] = []
    n_too_long = 0
    for ro, adv in adv_pairs:
        for s in build_seqs(renderer, ro, args.datum_source, st):
            if sum(s.mask) == 0:
                continue
            if len(s.tokens) > args.max_seq_tokens:
                n_too_long += 1
                continue
            items.append((s, adv))
    sem = asyncio.Semaphore(args.score_concurrency)

    async def score(client, s: Seq):
        async with sem:
            return await client.compute_logprobs_async(types.ModelInput.from_ints(s.tokens))

    # 采样侧 logprob：同一份 sampler 权重对同一串 token 打分（见文件头说明）
    q_all = await asyncio.gather(*[score(sampling_client, s) for s, _ in items])
    base_all = await asyncio.gather(*[score(base_client, s) for s, _ in items]) if base_client else None

    datums, masks = [], []
    for k, ((s, adv), q) in enumerate(zip(items, q_all)):
        n = len(s.tokens)
        mask = s.mask[1:]  # 移位后：位置 i 预测 tokens[i+1]（文档 tinker/losses「shift by one」）
        qlp = [float(q[i + 1]) if mask[i] and q[i + 1] is not None else 0.0 for i in range(n - 1)]
        advs = [adv * m for m in mask]
        datums.append((s, mask, qlp, advs, base_all[k] if base_all else None))
        masks.append(mask)

    if args.kl_penalty_coef > 0 and base_all:
        # cookbook rl/metrics.py:incorporate_kl_penalty：adv += coef * mask * (avg_diff - diff)，diff = logq - logp_base
        diffs, tot, cnt = [], 0.0, 0.0
        for s, mask, qlp, advs, b in datums:
            d = [(qlp[i] - float(b[i + 1])) * mask[i] if b[i + 1] is not None else 0.0 for i in range(len(mask))]
            diffs.append(d)
            tot += sum(d)
            cnt += sum(mask)
        avg = tot / max(cnt, 1.0)
        for (s, mask, qlp, advs, b), d in zip(datums, diffs):
            for i in range(len(advs)):
                advs[i] += args.kl_penalty_coef * mask[i] * (avg - d[i])
        st_kl = avg
    else:
        st_kl = None

    out = []
    for s, mask, qlp, advs, _ in datums:
        out.append(types.Datum(
            model_input=types.ModelInput.from_ints(s.tokens[:-1]),
            loss_fn_inputs={"target_tokens": s.tokens[1:], "logprobs": qlp, "advantages": advs},
        ))
    return out, masks, {"build": asdict(st), "n_too_long": n_too_long, "kl_policy_base": st_kl,
                        "train_tokens": sum(len(s.tokens) for s, _ in items),
                        "action_tokens": int(sum(sum(s.mask) for s, _ in items))}


def kl_metrics(datums, masks, fwd_out) -> dict:
    """同 cookbook rl/metrics.py:compute_kl_sample_train（只统计 mask>0 的生成 token）。"""
    diffs, qs = [], []
    for d, m, o in zip(datums, masks, fwd_out.loss_fn_outputs):
        q = d.loss_fn_inputs["logprobs"].to_torch()
        p = o["logprobs"].to_torch()
        for i, mi in enumerate(m):
            if mi > 0:
                diffs.append(float(q[i] - p[i]))
                qs.append(float(q[i]))
    if not diffs:
        return {}
    return {"kl_sample_train_v1": sum(diffs) / len(diffs),
            "kl_sample_train_v2": 0.5 * sum(x * x for x in diffs) / len(diffs),
            "entropy": -sum(qs) / len(qs)}


async def train_step(args, tc, datums):
    """forward_backward 与 optim_step 先后入队再等结果，同 cookbook rl/train.py:train_step 的流水线写法。
    AdamParams 取 cookbook 同一处的值（beta1=0.9, beta2=0.95, eps=1e-8）。"""
    cfg = json.loads(args.loss_fn_config) if args.loss_fn_config else None
    fwd_fut = await tc.forward_backward_async(datums, loss_fn=args.loss_fn, loss_fn_config=cfg)
    opt_fut = await tc.optim_step_async(types.AdamParams(learning_rate=args.learning_rate, beta1=0.9,
                                                         beta2=0.95, eps=1e-8))
    fwd = await fwd_fut.result_async()
    opt = await opt_fut.result_async()
    return fwd, opt


def est_cost(args, rollouts, score_tokens: int, train_tokens: int) -> float:
    pt = sum(int(r.raw.get("prompt_tokens") or 0) for r in rollouts)
    ct = sum(int(r.raw.get("completion_tokens") or 0) for r in rollouts)
    cf = args.assumed_cache_frac
    return (pt * (cf * args.price_cached_prefill + (1 - cf) * args.price_prefill) + ct * args.price_sample
            + score_tokens * args.price_prefill + train_tokens * args.price_train) / 1e6


# ---------------------------------------------------------------------------
async def run(args) -> None:
    global LOG_FILE
    run_dir = args.run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    LOG_FILE = run_dir / "train.log"
    (run_dir / "config.json").write_text(json.dumps({k: str(v) if isinstance(v, Path) else v
                                                     for k, v in vars(args).items()}, ensure_ascii=False, indent=2))
    manifest = load_manifest(args.manifest)
    train_tasks = resolve_tasks(args.train_tasks, manifest)
    holdout_tasks = resolve_tasks(args.holdout_tasks, manifest) if args.eval_every else []
    check_disjoint(train_tasks, holdout_tasks)
    log(f"train={len(train_tasks)} 题 x {args.group_size}，holdout={len(holdout_tasks)} 题 x {args.eval_n_per_task}，"
        f"max_steps={args.max_steps}，model={args.base_model}，dry_run={args.dry_run}")

    if args.dry_run:
        # tokenizer 用本机 HF 缓存里的真货（首次需联网下载一次），所以渲染/掩码走的是真实路径
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        from train.tinker.fake_tinker import FakeServiceClient
        service = FakeServiceClient()
        os.environ.setdefault(args.api_key_env, "dry-run-not-a-key")
        rcfg = RunnerConfig(mode="mock")
    else:
        if not os.environ.get(args.api_key_env):
            raise SystemExit(f"{args.api_key_env} 未设置")
        service = tinker.ServiceClient()  # 读 TINKER_API_KEY（文档 tinker/sdk-cheatsheet「Create clients」）
        rcfg = RunnerConfig(mode=args.runner, concurrency=args.concurrency, search=args.search,
                            extra_args=args.runner_extra.split() if args.runner_extra else [],
                            remote_host=args.remote_host, remote_port=args.remote_port,
                            remote_sshpass=args.remote_sshpass, remote_root=args.remote_root,
                            remote_env_file=args.remote_env_file)
    runner = RolloutRunner(rcfg, log=log)

    # ---- 建训练客户端 / 断点续跑 -------------------------------------------------
    ckpt_file = run_dir / "checkpoints.jsonl"
    start = 0
    if ckpt_file.exists() and ckpt_file.read_text().strip():
        last = json.loads(ckpt_file.read_text().strip().splitlines()[-1])
        start = int(last["step"])
        # 文档 tinker/api-reference/serviceclient：create_training_client_from_state_with_optimizer 恢复权重+Adam 状态
        tc = await service.create_training_client_from_state_with_optimizer_async(last["state_path"])
        log(f"续跑：从 {last['state_path']}（已完成 {start} 步）恢复")
        for d in sorted((run_dir / "steps").glob("step-*")) + sorted((run_dir / "evals").glob("step-*")):
            if "." not in d.name and int(d.name.split("-")[1]) >= start:
                stale = d.with_name(d.name + f".stale-{int(time.time())}")
                d.rename(stale)  # 这些 rollout 是用存档之后、已丢失的权重采的，不能再用
                log(f"  旧结果移到 {stale.name}")
    elif args.init_from_state:
        # SFT 热身的权重做起点（sft_tinker.py）。from_state（不带 _with_optimizer）= 只装权重，Adam 从零开始。
        tc = await service.create_training_client_from_state_async(args.init_from_state,
                                                                   base_model=args.base_model)
        log(f"从 SFT 存档起步：{args.init_from_state}（只继承权重，Adam 状态重置）")
    else:
        # 文档 tinker/api-reference/serviceclient：create_lora_training_client(base_model, rank=32, …)
        tc = await service.create_lora_training_client_async(base_model=args.base_model, rank=args.lora_rank)

    renderer_name = pick_renderer_name(args)
    # 文档 cookbook/api-reference/renderers/get_renderer；TrainingClient.get_tokenizer
    renderer = renderers.get_renderer(renderer_name, tc.get_tokenizer())
    log(f"renderer={renderer_name}")
    base_client = (service.create_sampling_client(base_model=args.base_model)
                   if args.kl_penalty_coef > 0 else None)
    metrics = MetricsCSV(run_dir / "metrics.csv")
    cum_cost = metrics.cum_cost() if start else 0.0
    ttl = int(args.checkpoint_ttl_days * 86400) if args.checkpoint_ttl_days else None

    async def save_sampler(name: str) -> str:
        # 文档 tinker/api-reference/trainingclient#save_weights_for_sampler：返回带 .path 的响应，
        # 该 tinker:// 路径可直接作 OpenAI 兼容端点的 model（文档 tinker/compatible-apis/openai 第 2 条）
        fut = await tc.save_weights_for_sampler_async(name, ttl_seconds=ttl)
        return (await fut.result_async()).path

    async def eval_holdout(step: int, sampler: str) -> tuple[dict, float]:
        t0 = time.time()
        jsonl = runner.run(base_url=args.oai_base_url, model=sampler, api_key_env=args.api_key_env,
                           tasks=holdout_tasks, n_per_task=args.eval_n_per_task,
                           out_dir=run_dir / "evals" / f"step-{step:04d}", tag=f"eval{step:04d}")
        ho = load_rollouts(jsonl, tag=f"eval{step:04d}")
        m = rollout_metrics(ho, prefix="holdout")
        log(f"[step {step}] holdout reward={m['holdout_reward_mean']} {m['holdout_pass_rate_by_task']}")
        return m, time.time() - t0, est_cost(args, ho, 0, 0)

    if args.probe:
        from train.probe_report import report
        sampler = await save_sampler("probe-base")
        log(f"摸底：{sampler}，{len(train_tasks) + len(holdout_tasks)} 题 x {args.probe}")
        jsonl = runner.run(base_url=args.oai_base_url, model=sampler, api_key_env=args.api_key_env,
                           tasks=train_tasks + holdout_tasks, n_per_task=args.probe, out_dir=run_dir / "probe", tag="probe")
        report(jsonl, args.manifest)
        log(f"下一步：python train/tinker/check_render.py --rollouts {jsonl} --base-model {args.base_model}")
        return

    for step in range(start, args.max_steps + 1):
        t_step = time.time()
        sampler = await save_sampler(f"step-{step:04d}")
        row: dict = {"step": step, "sampler": sampler, "lr": args.learning_rate}
        is_eval = bool(holdout_tasks) and (step % args.eval_every == 0 or step == args.max_steps)
        eval_cost = 0.0
        if is_eval:
            hm, row["holdout_s"], eval_cost = await eval_holdout(step, sampler)
            row.update(hm)
        if step == args.max_steps:  # 最后一步只评估、不再训练
            cum_cost += eval_cost
            row.update(est_cost_usd=eval_cost, cum_cost_usd=cum_cost, step_s=time.time() - t_step)
            metrics.append(row)
            break

        # ---- 采样 ------------------------------------------------------------
        t0 = time.time()
        tag = f"s{step:04d}"
        jsonl = runner.run(base_url=args.oai_base_url, model=sampler, api_key_env=args.api_key_env,
                           tasks=train_tasks, n_per_task=args.group_size,
                           out_dir=run_dir / "steps" / f"step-{step:04d}", tag=tag)
        rollouts = load_rollouts(jsonl, tag=tag)
        row["rollout_s"] = time.time() - t0
        row.update(rollout_metrics(rollouts, prefix="train"))

        # ---- 优势 + datum ------------------------------------------------------
        adv_pairs, gst = compute_advantages(rollouts, normalize=args.adv_norm)
        row.update(n_groups=gst.n_groups, n_groups_with_signal=gst.n_groups_with_signal)
        log(f"[step {step}] {gst.n_valid}/{gst.n_total} 有效（env_error {gst.n_env_error}），"
            f"{gst.n_groups_with_signal}/{gst.n_groups} 题有信号，reward={row.get('train_reward_mean')}")
        t1 = time.time()
        sc = tc.create_sampling_client(sampler)  # 与 rollout 同一份权重，用来重算 q
        datums, masks, dst = await make_datums(args, renderer, sc, base_client, adv_pairs)
        row.update(n_datums=len(datums), train_tokens=dst["train_tokens"], action_tokens=dst["action_tokens"],
                   kl_policy_base=dst["kl_policy_base"])
        log(f"[step {step}] datum={len(datums)} tokens={dst['train_tokens']} 生成={dst['action_tokens']} "
            f"超长丢弃={dst['n_too_long']} 构造={dst['build']}")

        # ---- 训练 ------------------------------------------------------------
        if datums:
            fwd, opt = await train_step(args, tc, datums)
            row["loss"] = (fwd.metrics or {}).get("loss:sum")
            row.update(kl_metrics(datums, masks, fwd))
        else:
            log(f"[step {step}] 没有可训练的 datum，本步跳过参数更新")
        row["train_s"] = time.time() - t1
        cost = eval_cost + est_cost(args, rollouts, dst["train_tokens"] * (2 if base_client else 1),
                                    dst["train_tokens"] if datums else 0)
        cum_cost += cost
        row.update(est_cost_usd=cost, cum_cost_usd=cum_cost, step_s=time.time() - t_step)
        metrics.append(row)

        # ---- 存档 ------------------------------------------------------------
        done = step + 1
        if done % args.save_every == 0 or done == args.max_steps:
            fut = await tc.save_state_async(f"state-{done:04d}", ttl_seconds=ttl)
            path = (await fut.result_async()).path
            with open(ckpt_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"step": done, "state_path": path, "sampler_path": sampler,
                                    "time": time.strftime("%F %T")}) + "\n")

        for s, rule, msg in check_alerts(read_metrics(run_dir / "metrics.csv")):
            if s == step:
                log(f"[ALERT] {rule}：{msg}")

    log(f"完成。估算累计费用 ${cum_cost:.2f}。画图：python monitor/plot.py {run_dir / 'metrics.csv'}")


def main(argv=None) -> None:
    args = parse_args(argv)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
