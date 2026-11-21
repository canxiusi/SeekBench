#!/usr/bin/env python3
"""开训前必跑：核对「训练侧 renderer 渲染的 prompt」与「端点侧 HF chat template 渲染的 prompt」逐 token 一致。

不需要 Tinker key，只需要 tokenizer（HF 上下载，约 10MB）。在摸底 rollout 的输出上跑：

  python train/tinker/check_render.py --rollouts runs/<run>/baseline/rollouts.jsonl \
      --base-model Qwen/Qwen3.6-35B-A3B:peft:262144 --renderers qwen3_5,qwen3_5_preserve_thinking

对每个请求（capture.jsonl 里主链上的每一次调用）：
  renderer.build_generation_prompt(消息)  vs  tokenizer.apply_chat_template(消息, tools, add_generation_prompt=True)
输出每个 renderer 的一致率、第一处分歧的上下文，以及按该 renderer 合并后的 datum 数和训练 token 数。
一致率不到 100% 时，训练的 token 就不是模型采样时看到的 token，先修再开训。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tinker_cookbook import model_info, renderers  # noqa: E402
from tinker_cookbook.tokenizer_utils import get_tokenizer  # noqa: E402

from train.common.rollouts import load_rollouts  # noqa: E402
from train.tinker.render import (BuildStats, hf_generation_prompt, merge_transitions,  # noqa: E402
                                 prepare_conversation, transitions_from_capture)


def check(rollouts_path: Path, base_model: str, renderer_names: list[str], max_rollouts: int, verbose: int) -> dict:
    tok = get_tokenizer(base_model)
    ros = [r for r in load_rollouts(rollouts_path) if not r.env_error or r.messages_path][:max_rollouts]
    report = {}
    for rname in renderer_names:
        r = renderers.get_renderer(rname, tok)
        n = ok = 0
        shown = 0
        total_tok = trained_tok = n_seqs = 0
        st_all = BuildStats()
        for ro in ros:
            reqs = ro.main_chain_requests()
            for rec in reqs:
                req = rec.get("request") or {}
                conv = prepare_conversation(r, req.get("messages") or [], req.get("tools"))
                ob = r.build_generation_prompt(conv).to_ints()
                try:
                    hf = hf_generation_prompt(tok, req.get("messages") or [], req.get("tools"))
                except Exception as e:  # noqa: BLE001
                    hf = None
                    err = f"{type(e).__name__}: {e}"
                n += 1
                if hf == ob:
                    ok += 1
                elif shown < verbose:
                    shown += 1
                    if hf is None:
                        print(f"  [{rname}] {ro.task_id}#{ro.attempt} seq={rec.get('seq')}: HF 渲染报错 {err[:200]}")
                    else:
                        i = next((k for k, (a, b) in enumerate(zip(hf, ob)) if a != b), min(len(hf), len(ob)))
                        print(f"  [{rname}] {ro.task_id}#{ro.attempt} seq={rec.get('seq')}: len hf={len(hf)} "
                              f"renderer={len(ob)}，第 {i} 个 token 起不同")
                        print("     HF      :", repr(tok.decode(hf[max(0, i - 30): i + 40])))
                        print("     renderer:", repr(tok.decode(ob[max(0, i - 30): i + 40])))
            st = BuildStats()
            seqs = merge_transitions(transitions_from_capture(r, reqs, st), st)
            st_all.n_requests += st.n_requests
            st_all.n_prefix_breaks += st.n_prefix_breaks
            st_all.n_action_mismatch += st.n_action_mismatch
            n_seqs += len(seqs)
            total_tok += sum(len(s.tokens) for s in seqs)
            trained_tok += int(sum(sum(s.mask) for s in seqs))
        rate = ok / n if n else float("nan")
        report[rname] = {"requests": n, "match": ok, "match_rate": rate, "datums": n_seqs,
                         "train_tokens_total": total_tok, "action_tokens": trained_tok,
                         "prefix_breaks": st_all.n_prefix_breaks, "action_mismatch": st_all.n_action_mismatch}
        print(f"[{rname}] prompt 与 HF 模板一致 {ok}/{n} ({rate:.1%}); {len(ros)} 条 rollout -> {n_seqs} 条 datum, "
              f"送训 token {total_tok}（其中生成 token {trained_tok}），前缀断裂 {st_all.n_prefix_breaks} 次")
    # 采样参数核对：RL 的重要性采样假设 rollout 是从模型原始分布采的；top_p/top_k/presence_penalty
    # 会截断或改写分布，使重算出的 q 与真实采样分布不符。这里列出 opencode 实际发出的采样参数。
    params: dict[str, set] = {}
    for ro in ros:
        for rec in ro.main_chain_requests():
            for k, v in (rec.get("request") or {}).items():
                if k not in ("messages", "tools", "model", "stream", "stream_options"):
                    params.setdefault(k, set()).add(json.dumps(v, ensure_ascii=False, sort_keys=True)[:80])
    print("opencode 实际发出的采样参数：", {k: sorted(v) for k, v in params.items()} or "（无，端点默认值）")
    best = max(report, key=lambda k: (report[k]["match_rate"], -report[k]["train_tokens_total"]))
    print(f"推荐 --renderer {best}（推荐渲染器 {model_info.get_recommended_renderer_names(base_model)}）")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rollouts", type=Path, required=True)
    ap.add_argument("--base-model", default="Qwen/Qwen3.6-35B-A3B:peft:262144")
    ap.add_argument("--renderers", default="qwen3_5,qwen3_5_preserve_thinking")
    ap.add_argument("--max-rollouts", type=int, default=50)
    ap.add_argument("--verbose", type=int, default=3, help="每个 renderer 最多打印几处分歧")
    a = ap.parse_args()
    rep = check(a.rollouts, a.base_model, a.renderers.split(","), a.max_rollouts, a.verbose)
    if not any(v["match_rate"] == 1.0 for v in rep.values()):
        sys.exit(2)


if __name__ == "__main__":
    main()
