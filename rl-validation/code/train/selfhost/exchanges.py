"""rollouts.jsonl + token_proxy 日志 -> art.Trajectory / art.TrajectoryGroup。

对应关系：
  rollout 的 capture.jsonl（run_rollouts 抓取代理逐请求保存的原始请求体 + 拼回的生成消息）
      --request_key() + response_sig()-->  token_proxy 日志里同一次调用的记录（实际发给 vLLM 的请求 + 带 token id 的完整响应）
每条 rollout 的主链请求（Rollout.main_chain_requests，标题生成等旁路不算）都要对上；对不上的 rollout 整条丢弃。

ART 的数据结构（openpipe-art 0.5.23，src/art/trajectories/__init__.py）：
  ChatCompletionsExchange(request=dict, response=openai ChatCompletion, start_time, end_time)
  TrajectoryExchanges(chat_completions=[...])
  Trajectory(exchanges=..., reward=float, metadata={...})      不能同时带 messages_and_choices
  TrajectoryGroup([Trajectory, ...])                             一组 = 同一道题本步的全部 rollout
ART 训练时按 prompt 前缀关系把同一 Trajectory 的多次请求连成一条或几条序列
（src/art/trajectories/_history.py 的 lineage/prefix 逻辑），只训练 SAMPLED 标记的 token。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from train.common.rollouts import Rollout, group_by_task
from train.selfhost.token_proxy import request_key, response_sig


def load_token_log(path: Path) -> dict[str, dict]:
    idx: dict[str, dict] = {}
    if not Path(path).exists():
        return idx
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("status") == 200 and rec.get("response"):
            # (请求, 生成内容) 联合做键：同题多次 rollout 的第一轮请求完全相同，只能靠生成内容区分
            idx[rec["key"] + ":" + rec["resp_sig"]] = rec
    return idx


def _ts(x: float) -> datetime:
    return datetime.fromtimestamp(x, tz=timezone.utc)


def rollout_exchanges(ro: Rollout, token_idx: dict[str, dict]) -> tuple[list[dict], int]:
    """返回 (exchange 原始字段列表, 对不上的请求数)。"""
    out, missing = [], 0
    for rec in ro.main_chain_requests():
        req = rec.get("request")
        if not isinstance(req, dict):
            continue
        gen = (rec.get("response") or {}).get("message")
        if rec.get("status") not in (None, 200) or gen is None:
            continue  # 端点报错（如上下文超长）或被中断的请求：没有生成内容，不参与训练，也不算对不上
        tok = token_idx.get(request_key(req) + ":" + response_sig(gen))
        if tok is None:
            missing += 1
            continue
        out.append({"request": tok["request_sent"], "response": tok["response"],
                    "start_time": _ts(tok["t_start"]), "end_time": _ts(tok["t_end"])})
    return out, missing


def build_groups(adv_rollouts: list[Rollout], token_idx: dict[str, dict], art_mod):
    """adv_rollouts：本步有效（非 env_error）的 rollout。ART 自己做组内优势（LocalBackend.train 的
    scale_rewards/normalize_advantages 参数），这里只按题分组、填 reward。全组同分的组 ART 也会跳过。"""
    from openai.types.chat import ChatCompletion
    from art.trajectories import ChatCompletionsExchange, TrajectoryExchanges

    groups, stats = [], {"rollouts_used": 0, "rollouts_dropped_unmatched": 0, "requests_missing": 0}
    for tid, ros in group_by_task(adv_rollouts).items():
        trajs = []
        for ro in ros:
            exs, missing = rollout_exchanges(ro, token_idx)
            stats["requests_missing"] += missing
            if missing or not exs:
                stats["rollouts_dropped_unmatched"] += 1
                continue
            ex_objs = [ChatCompletionsExchange(request=e["request"],
                                               response=ChatCompletion.model_validate(e["response"]),
                                               start_time=e["start_time"], end_time=e["end_time"]) for e in exs]
            trajs.append(art_mod.Trajectory(
                exchanges=TrajectoryExchanges(chat_completions=ex_objs), reward=float(ro.reward),
                metadata={"task_id": tid, "attempt": ro.attempt},
                metrics={"n_search_calls": ro.n_search_calls, "n_tool_calls": ro.n_tool_calls}))
            stats["rollouts_used"] += 1
        if len(trajs) >= 2:
            groups.append(art_mod.TrajectoryGroup(trajs, metadata={"task_id": tid}))
    return groups, stats
