#!/usr/bin/env python3
"""自建 GPU 后端：OpenPipe ART（LocalBackend：vLLM 推理 + Unsloth LoRA 训练，单机）。

  # 全流程演练（本机即可，需 `uv pip install openpipe-art==0.5.23`，不需要 GPU）
  python train/selfhost/train_art.py --dry-run --run-dir runs/dry-art --max-steps 4

  # 真跑（GPU 机上，见 code/README.md「自建 GPU：ART」）
  python train/selfhost/train_art.py --run-dir runs/art-lite --train-tasks <8 个 id> --group-size 4 --max-steps 50 \
      --runner ssh --remote-host <harbor-host> --remote-root /path/to/rl-validation/code \
      --public-base-url http://127.0.0.1:18000/v1

为什么选 ART 而不是 verl，一句话：ART 的设计就是「外部 agent 调 OpenAI
兼容端点产出轨迹 -> 后端只负责训练」，正好对上我们「Harbor 在另一台机器、由 run_rollouts.py 驱动」的结构；
verl 要求 rollout 在它自己的 AgentLoop 里跑，它的文档明确反对把最终消息重新套模板来训练。

每一步：
  1. 当前权重名 = model.get_inference_name(<ART 已完成的更新次数>)，即 "<name>@<n>"（src/art/local/backend.py 的命名）；
     某步没有可训练的组时不更新，下一步继续用同一个权重，并先确认 vLLM 里确实有这个名字
  2. （每 --eval-every 步）holdout 只评估
  3. run_rollouts --base-url <Harbor 侧看到的 token_proxy 地址> --model <name>@<step>
     请求链路：opencode -> run_rollouts 抓取代理 -> SSH 隧道 -> token_proxy(本机) -> ART 管的 vLLM
  4. 读 rollouts.jsonl，剔除 env_error，丢掉全组同分（无信号）的题
  5. 用 capture.jsonl 的原始请求对上 token_proxy 日志，构造 art.Trajectory(exchanges=…)（exchanges.py）
  6. backend.train(model, groups, learning_rate=…, loss_fn=…)：ART 内部做组内优势、按 vLLM 返回的
     采样 logprob 做重要性采样修正（loss_fn 只有 "cispo" | "ppo"，默认 cispo，见 LocalBackend.train 签名）、
     训完把新 LoRA 载入 vLLM（文档 docs/fundamentals/training-loop.mdx 第 2 节）
  7. metrics.csv 记一行。ART 每步自动存 checkpoint，续跑时 model.get_step() 返回已完成步数
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

RL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RL_ROOT))

from monitor.alerts import check_alerts  # noqa: E402
from monitor.metrics import MetricsCSV, read_metrics, rollout_metrics  # noqa: E402
from train.common.rollouts import compute_advantages, load_rollouts  # noqa: E402
from train.common.runner import RolloutRunner, RunnerConfig  # noqa: E402
from train.common.tasks import check_disjoint, load_manifest, resolve_tasks  # noqa: E402
from train.selfhost.exchanges import build_groups, load_token_log  # noqa: E402


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


LOG_FILE: Path | None = None


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("模型")
    g.add_argument("--base-model", default="Qwen/Qwen3.6-35B-A3B", help="HF 模型名（与 Tinker 默认同一个模型）")
    g.add_argument("--model-name", default="websearch-rl", help="vLLM 里 LoRA 的服务名前缀，请求时用 <name>@<step>")
    g.add_argument("--project", default="websearch-rl-verify")
    g.add_argument("--lora-rank", type=int, default=32)
    g.add_argument("--lora-alpha", type=int, default=64)
    g.add_argument("--lora-target-modules", default="",
                   help="逗号分隔，留空=ART 按模型给的默认值。MoE 默认含 experts（30B-A3B 每个检查点约 3GB），"
                        "磁盘紧时只挂注意力：q_proj,k_proj,v_proj,o_proj")
    g.add_argument("--max-seq-length", type=int, default=131072,
                   help="训练与 vLLM 的最大长度（InitArgs.max_seq_length / EngineArgs.max_model_len）。"
                        "超长的 rollout ART 会丢弃不截断（local/backend.py）。256K 需先在卡上实测显存")
    g.add_argument("--load-in-4bit", action="store_true", help="InitArgs.load_in_4bit（不加=bf16 LoRA；单卡 35B-A3B 需要加）")
    g.add_argument("--trainer-gpus", default="", help="专用模式：训练卡，如 0。留空=单卡共享模式（训练时 vLLM 休眠）")
    g.add_argument("--inference-gpus", default="", help="专用模式：推理卡，如 1,2,3；tensor_parallel_size=卡数")
    g.add_argument("--gpu-memory-utilization", type=float, default=0.85)
    g.add_argument("--learning-rate", type=float, default=1e-5)
    g.add_argument("--init-adapter", type=Path, default=None,
                   help="从已有 LoRA 适配器（PEFT 目录，如 SFT 产物）接着训：首次运行时放进 ART 的 checkpoints/0000；"
                        "秩与目标模块须与本次 LoRA 配置一致")
    g.add_argument("--exception-reward", type=float, default=None,
                   help="agent 异常退出 / 端点报错的作答按这个分进训练（如 0 = 惩罚死循环、撑爆上下文）；不设则剔除")
    g.add_argument("--loss-fn", default="cispo", choices=["cispo", "ppo"], help="LocalBackend.train 只支持这两个")
    g.add_argument("--chat-template-kwargs", default='{"preserve_thinking": true}')
    g.add_argument("--tool-call-parser", default="qwen3_coder",
                   help="vLLM 工具调用解析器：Qwen3.6 用 qwen3_coder，Qwen3-8B/14B 等老 Qwen3 用 hermes")

    g = ap.add_argument_group("任务与步数")
    g.add_argument("--manifest", type=Path, default=RL_ROOT / "manifest.json")
    g.add_argument("--train-tasks", default="train")
    g.add_argument("--holdout-tasks", default="holdout")
    g.add_argument("--group-size", type=int, default=4)
    g.add_argument("--max-steps", type=int, default=50)
    g.add_argument("--eval-every", type=int, default=5)
    g.add_argument("--eval-n-per-task", type=int, default=4)

    g = ap.add_argument_group("网络与 rollout")
    g.add_argument("--proxy-listen", default="127.0.0.1:18000", help="token_proxy 监听地址（本机）")
    g.add_argument("--public-base-url", default="http://127.0.0.1:18000/v1",
                   help="Harbor 主机上看到的 token_proxy 地址（经 ssh -R 隧道，见 ssh_tunnel.md）")
    g.add_argument("--api-key-env", default="RL_SELFHOST_KEY", help="run_rollouts 要求有个 key 变量；自建 vLLM 不校验")
    g.add_argument("--runner", default="ssh", choices=["local", "ssh", "http"])
    g.add_argument("--service-url", default="http://127.0.0.1:19000", help="--runner http 时 rollout 服务地址（经隧道）")
    g.add_argument("--concurrency", type=int, default=3)
    g.add_argument("--search", default="on", choices=["on", "off"])
    g.add_argument("--runner-extra", default="")
    g.add_argument("--remote-host", default="")
    g.add_argument("--remote-port", type=int, default=0, help="0=用 ~/.ssh/config 别名里的端口")
    g.add_argument("--remote-sshpass", action="store_true")
    g.add_argument("--remote-root", default="", help="--runner ssh/http 必填：Harbor 主机上 rl-validation/code/ 的绝对路径")

    g = ap.add_argument_group("其他")
    g.add_argument("--run-dir", type=Path, required=True)
    g.add_argument("--gpu-cost-per-hour", type=float, default=0.0, help="租卡总价 $/h，用于 metrics 里的费用估算")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--swanlab", default="off", choices=["off", "local", "cloud"],
                   help="同时把 metrics 每行记到 SwanLab；local 写 <run-dir>/swanlog，用 `swanlab watch` 看")
    g.add_argument("--probe", type=int, default=0, metavar="N",
                   help="摸底：第 0 步（空 LoRA = 基座）把 train+holdout 每题跑 N 次，出报告后退出，不训练")
    return ap.parse_args(argv)


def _gpus(s: str) -> list[int]:
    return [int(x) for x in s.split(",") if x.strip()]


async def setup_model(args, run_dir: Path):
    """返回 (art 模块, backend, model)。真跑时还会起 token_proxy 线程。"""
    if args.dry_run:
        import art
        from train.selfhost.fake_art import FakeBackend, FakeModel
        backend = FakeBackend(path=str(run_dir / ".art"))
        model = FakeModel(name=args.model_name, run_name=run_dir.name, project=args.project, base_model=args.base_model)
        await model.register(backend)
        return art, backend, model

    import art
    from art.local import LocalBackend  # 文档 docs/fundamentals/art-backend.mdx「LocalBackend」

    internal: dict = {
        # 字段名见 src/art/dev/model.py: InternalModelConfig / InitArgs；src/art/dev/engine.py: EngineArgs
        # 显式写 load_in_4bit 并要求用原名：否则 Unsloth 会把基座名换成 unsloth/* 镜像再去下载（离线时找不到）
        "init_args": {"max_seq_length": args.max_seq_length, "gpu_memory_utilization": args.gpu_memory_utilization,
                      "load_in_4bit": args.load_in_4bit, "use_exact_model_name": True},
        # vLLM 默认 max_lora_rank=16，比 --lora-rank 小时载入 LoRA 直接报错
        "engine_args": {"max_model_len": args.max_seq_length, "gpu_memory_utilization": args.gpu_memory_utilization,
                        "max_lora_rank": args.lora_rank},
        "chat_template_kwargs": json.loads(args.chat_template_kwargs),
    }
    tg, ig = _gpus(args.trainer_gpus), _gpus(args.inference_gpus)
    if tg or ig:
        # 专用模式：训练卡与推理卡分开，不能重叠；推理多卡要求 tensor_parallel_size == 推理卡数（src/art/dev/validate.py）
        internal["trainer_gpu_ids"], internal["inference_gpu_ids"] = tg, ig
        internal["engine_args"]["tensor_parallel_size"] = len(ig)
    backend = LocalBackend(path=str(run_dir / ".art"))
    model = art.TrainableModel(
        name=args.model_name, run_name=run_dir.name, project=args.project, base_model=args.base_model,
        lora_config={"rank": args.lora_rank, "alpha": args.lora_alpha,  # dev/model.py: LoRAConfig
                     **({"target_modules": [m.strip() for m in args.lora_target_modules.split(",") if m.strip()]}
                        if args.lora_target_modules else {})},
        base_path=str(run_dir / ".art"), report_metrics=[],
        _internal_config=internal,
    )
    # vLLM 服务参数（dev/openai_server.py: ServerArgs）。ART 默认 tool_call_parser="hermes"，
    # Qwen3.6 模型卡给的是 --reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_coder。
    await model.register(backend, _openai_client_config={"server_args": {
        "enable_auto_tool_choice": True, "tool_call_parser": args.tool_call_parser, "reasoning_parser": "qwen3"}})
    log(f"vLLM 已起：{model.inference_base_url}")

    from http.server import ThreadingHTTPServer
    from train.selfhost.token_proxy import make_handler
    host, port = args.proxy_listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), make_handler(
        model.inference_base_url, str(run_dir / "token_log.jsonl"), json.loads(args.chat_template_kwargs),
        model.inference_api_key or "default"))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"token_proxy {args.proxy_listen} -> {model.inference_base_url}；Harbor 侧地址 {args.public_base_url}")
    return art, backend, model


def assert_served(model, name: str) -> None:
    """开跑一批 rollout 前确认 vLLM 正在服务这个权重名；不在就停，免得整批请求 404 却照样判出分来。"""
    import urllib.request
    req = urllib.request.Request(model.inference_base_url.rstrip("/") + "/models",
                                 headers={"Authorization": f"Bearer {model.inference_api_key or 'default'}"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as r:
        served = [m["id"] for m in json.loads(r.read())["data"]]
    if name not in served:
        raise SystemExit(f"vLLM 没有 {name}（在服务的：{served}），停止，不发 rollout")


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
    os.environ.setdefault(args.api_key_env, "selfhost-no-auth")
    if args.dry_run:
        rcfg = RunnerConfig(mode="mock")
    else:
        rcfg = RunnerConfig(mode=args.runner, concurrency=args.concurrency, search=args.search,
                            extra_args=args.runner_extra.split() if args.runner_extra else [],
                            remote_host=args.remote_host, remote_port=args.remote_port,
                            remote_sshpass=args.remote_sshpass, remote_root=args.remote_root,
                            remote_inline_env={args.api_key_env: "selfhost-no-auth"},
                            service_url=args.service_url)
    runner = RolloutRunner(rcfg, log=log)
    ctk = json.loads(args.chat_template_kwargs)
    token_log = run_dir / "token_log.jsonl"

    if args.exception_reward is not None:
        from train.common.rollouts import set_exception_reward
        set_exception_reward(args.exception_reward)
    if args.init_adapter and not args.dry_run:
        import shutil
        ck = run_dir / ".art" / args.project / "models" / args.model_name / "checkpoints"
        if not ck.exists():
            shutil.copytree(args.init_adapter, ck / "0000")
            log(f"初始权重：{args.init_adapter} -> {ck / '0000'}")
    art_mod, backend, model = await setup_model(args, run_dir)
    # 步号（step）与 ART 的参数更新次数不是一回事：某步全组同分时不训练，更新次数不涨、步号照样往前走。
    # 续跑从 metrics.csv 最后一行的下一步开始；采样永远用 ART 当前最新的权重（见循环里的 name）。
    metrics = MetricsCSV(run_dir / "metrics.csv")
    last = metrics.last_step()
    start = 0 if last is None else last + 1
    if start:
        log(f"续跑：metrics 已记到第 {last} 步，ART 已有 {await model.get_step()} 次参数更新")
        for d in sorted((run_dir / "steps").glob("step-*")) + sorted((run_dir / "evals").glob("step-*")):
            if "." not in d.name and int(d.name.split("-")[1]) >= start:
                d.rename(d.with_name(d.name + f".stale-{int(time.time())}"))
    swan = None
    if args.swanlab != "off":
        try:  # 看板只是旁路，起不来不能把已经加载好的模型带崩
            import swanlab
            swan = swanlab.init(project=args.project, experiment_name=run_dir.name, mode=args.swanlab,
                                logdir=str(run_dir / "swanlog"), config={k: str(v) for k, v in vars(args).items()})
        except Exception as e:  # noqa: BLE001
            log(f"[WARN] SwanLab 没起来，只写 metrics.csv：{type(e).__name__}: {e}")

    def record(row: dict) -> None:
        metrics.append(row)
        if swan is not None:
            swan.log({k: v for k, v in row.items() if isinstance(v, (int, float)) and k != "step"}, step=row["step"])
    if swan is not None and start:  # 续跑会新开一个 SwanLab 实验：把已有的行补进去，曲线从第 0 步连续
        for old_row in read_metrics(run_dir / "metrics.csv"):
            swan.log({k: v for k, v in old_row.items() if isinstance(v, (int, float)) and k != "step"},
                     step=int(old_row["step"]))
    cum_cost = metrics.cum_cost() if start else 0.0
    log(f"train={len(train_tasks)} 题 x {args.group_size}，holdout={len(holdout_tasks)} 题，max_steps={args.max_steps}，"
        f"dry_run={args.dry_run}")

    def do_rollouts(tasks, n, out_dir, tag, name):
        jsonl = runner.run(base_url=args.public_base_url, model=name, api_key_env=args.api_key_env,
                           tasks=tasks, n_per_task=n, out_dir=out_dir, tag=tag)
        if args.dry_run:  # 模拟 token_proxy 在线时会写下的记录
            from train.selfhost.fake_art import synth_token_log
            synth_token_log(jsonl, token_log, ctk)
        return load_rollouts(jsonl, tag=tag)

    if args.probe:
        from train.probe_report import report
        name = model.get_inference_name(await model.get_step())
        log(f"摸底：{name}，{len(train_tasks) + len(holdout_tasks)} 题 x {args.probe}")
        report_ros = do_rollouts(train_tasks + holdout_tasks, args.probe, run_dir / "probe", "probe", name)
        report(run_dir / "probe" / "rollouts.jsonl", args.manifest)
        _, bst = build_groups([r for r in report_ros if not r.excluded_from_training], load_token_log(token_log), art_mod)
        log(f"token 对齐检查：{bst}（requests_missing 应为 0）")
        return

    for step in range(start, args.max_steps + 1):
        t_step = time.time()
        # 必须按 ART 实际的更新次数取名：上一步没训练时 ART 不会产生新 checkpoint，
        # 用步号取名会请求一个不存在的 LoRA（vLLM 404，判分照样给出 nop 分，数据全假）
        name = model.get_inference_name(await model.get_step())
        if not args.dry_run:
            assert_served(model, name)
        row: dict = {"step": step, "sampler": name, "lr": args.learning_rate}
        if holdout_tasks and (step % args.eval_every == 0 or step == args.max_steps):
            t0 = time.time()
            ho = do_rollouts(holdout_tasks, args.eval_n_per_task, run_dir / "evals" / f"step-{step:04d}",
                             f"eval{step:04d}", name)
            row.update(rollout_metrics(ho, prefix="holdout"))
            row["holdout_s"] = time.time() - t0
            log(f"[step {step}] holdout reward={row['holdout_reward_mean']}")
        if step == args.max_steps:
            row["step_s"] = time.time() - t_step
            record(row)
            break

        t0 = time.time()
        rollouts = do_rollouts(train_tasks, args.group_size, run_dir / "steps" / f"step-{step:04d}", f"s{step:04d}", name)
        row["rollout_s"] = time.time() - t0
        row.update(rollout_metrics(rollouts, prefix="train"))
        adv_pairs, gst = compute_advantages(rollouts)  # 只用来挑出有信号的题；优势由 ART 自己算
        row.update(n_groups=gst.n_groups, n_groups_with_signal=gst.n_groups_with_signal)
        signal = [r for r, _ in adv_pairs]
        groups, bst = build_groups(signal, load_token_log(token_log), art_mod)
        log(f"[step {step}] {gst.n_valid}/{gst.n_total} 有效，{gst.n_groups_with_signal}/{gst.n_groups} 题有信号，"
            f"reward={row.get('train_reward_mean')}；exchange 对齐 {bst}")

        t1 = time.time()
        if groups:
            # 签名见 src/art/local/backend.py: LocalBackend.train(model, trajectory_groups, *, learning_rate, loss_fn, ...)
            res = await backend.train(model, groups, learning_rate=args.learning_rate, loss_fn=args.loss_fn)
            m = res.metrics or {}
            # 指标名见 src/art/unsloth/train.py 的映射表（loss/train, loss/entropy, loss/kl_div, loss/kl_policy_ref）
            row.update(loss=m.get("loss/train"), entropy=m.get("loss/entropy"),
                       kl_sample_train_v1=m.get("loss/kl_div"), kl_policy_base=m.get("loss/kl_policy_ref"),
                       n_datums=sum(len(g.trajectories) for g in groups))
            if "dry_run/n_histories" in m:
                log(f"[step {step}] (dry-run) {m['dry_run/n_trajectories']} 条轨迹被 ART 连成 "
                    f"{m['dry_run/n_histories']} 条序列，采样 token {m['dry_run/sampled_tokens']}")
        else:
            log(f"[step {step}] 没有可训练的组，跳过")
        row["train_s"] = time.time() - t1
        row["step_s"] = time.time() - t_step
        cost = args.gpu_cost_per_hour * row["step_s"] / 3600
        cum_cost += cost
        row.update(est_cost_usd=cost, cum_cost_usd=cum_cost)
        record(row)
        for s, rule, msg in check_alerts(read_metrics(run_dir / "metrics.csv")):
            if s == step:
                log(f"[ALERT] {rule}：{msg}")
    log(f"完成。画图：python monitor/plot.py {run_dir / 'metrics.csv'}")


def main(argv=None) -> None:
    asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    main()
