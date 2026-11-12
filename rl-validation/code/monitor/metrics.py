"""每步一行写 metrics.csv。两套后端共用，只依赖标准库。

列（固定顺序，后端没有的值留空）：
  step                 训练步（第 step 步采样所用的权重 = 第 step 次参数更新之前的权重）
  time                 写入时间
  sampler              本步采样用的权重（tinker://… 或 name@step）
  n_rollouts           本步训练集 rollout 总数（含 env_error）
  n_env_error          判分环境故障条数（没有 reward.json）
  env_error_rate       n_env_error / n_rollouts
  train_reward_mean    训练集有效 rollout 的平均奖励（env_error 已剔除）
  train_pass_rate_by_task  JSON：{task_id: 通过率}
  n_groups / n_groups_with_signal  参与分组的题数 / 组内奖励不全相同、真正产生梯度的题数
  holdout_reward_mean / holdout_pass_rate_by_task / holdout_n   每 eval_every 步一次，其余步留空
  mean_search_calls / mean_tool_calls / mean_turns   有效 rollout 平均值（来自 rollouts.jsonl）
  mean_traj_tokens     有效 rollout 的平均最终上下文长度（最后一次请求的 prompt+completion tokens）
  n_datums / train_tokens / action_tokens   送进 forward_backward 的 datum 数、总 token、其中生成 token
  loss / kl_sample_train_v1 / kl_sample_train_v2 / entropy / kl_policy_base   后端给的话就记
  lr, rollout_s, holdout_s, train_s, step_s, est_cost_usd, cum_cost_usd

SFT 热身（train/tinker/sft_tinker.py、train/selfhost/sft_selfhost.py）复用上面的
step / time / sampler / lr / loss / n_datums / train_tokens / action_tokens / 计时 / 费用列，
另外只用下面这几列（RL 的行里这些留空，SFT 的行里 rollout/奖励那些列留空）：
  phase                "sft"；RL 的行留空（历史 RL 的 metrics.csv 没有这列，读的时候按 None 处理）
  epoch                第几遍数据
  train_nll            本批 assistant token 的平均 NLL（cookbook compute_mean_nll）
  train_bpb            同一批的 bits-per-byte（cookbook compute_bpb，跨 tokenizer 可比）
  holdout_nll / holdout_bpb   held-out 集上的同两个数，每 eval_every 步一次，其余步留空
  n_dropped_too_long   超过长度上限被整条丢弃的样本数（累计值，不截断）
  cum_train_tokens     本次运行累计送进 forward_backward 的 token 数
"""
from __future__ import annotations

import csv
import json
import time
from pathlib import Path
from typing import Any, Iterable

COLUMNS = [
    "step", "time", "sampler",
    "n_rollouts", "n_env_error", "env_error_rate",
    "train_reward_mean", "train_pass_rate_by_task", "n_groups", "n_groups_with_signal",
    "holdout_reward_mean", "holdout_pass_rate_by_task", "holdout_n",
    "mean_search_calls", "mean_tool_calls", "mean_turns", "mean_traj_tokens",
    "n_datums", "train_tokens", "action_tokens",
    "loss", "kl_sample_train_v1", "kl_sample_train_v2", "entropy", "kl_policy_base",
    "lr", "rollout_s", "holdout_s", "train_s", "step_s", "est_cost_usd", "cum_cost_usd",
    # SFT 热身专用列（追加在末尾：已有的 RL metrics.csv 仍能被 read_metrics 读）
    "phase", "epoch", "train_nll", "train_bpb", "holdout_nll", "holdout_bpb",
    "n_dropped_too_long", "cum_train_tokens",
]


def _mean(xs: Iterable[float]) -> float | None:
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def final_context_tokens(rollout) -> int | None:
    """最后一次主链请求的 prompt_tokens + completion_tokens（抓取代理记下的端点 usage）。"""
    try:
        reqs = rollout.main_chain_requests()
    except Exception:  # noqa: BLE001
        return None
    best = None
    for rec in reqs:
        u = (rec.get("response") or {}).get("usage") or {}
        if u.get("prompt_tokens") is not None:
            v = int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)
            best = v if best is None else max(best, v)
    return best


def rollout_metrics(rollouts: list, prefix: str = "train") -> dict[str, Any]:
    """rollouts: list[train.common.rollouts.Rollout]。"""
    n = len(rollouts)
    valid = [r for r in rollouts if not r.excluded_from_training]
    n_err = n - len(valid)
    by_task: dict[str, list[float]] = {}
    for r in valid:
        by_task.setdefault(r.task_id, []).append(r.reward)
    pass_rate = {t: sum(v) / len(v) for t, v in sorted(by_task.items())}
    out: dict[str, Any] = {
        f"{prefix}_reward_mean": _mean(r.reward for r in valid),
        f"{prefix}_pass_rate_by_task": json.dumps(pass_rate, ensure_ascii=False),
    }
    if prefix == "train":
        lens = [x for x in (final_context_tokens(r) for r in valid) if x is not None]
        out.update({
            "n_rollouts": n, "n_env_error": n_err, "env_error_rate": (n_err / n) if n else None,
            "mean_search_calls": _mean(r.n_search_calls for r in valid),
            "mean_tool_calls": _mean(r.n_tool_calls for r in valid),
            "mean_turns": _mean(r.n_turns for r in valid),
            "mean_traj_tokens": _mean(lens),
        })
    else:
        out[f"{prefix}_n"] = len(valid)
    return out


class MetricsCSV:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            with open(self.path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(COLUMNS)

    def append(self, row: dict[str, Any]) -> None:
        row = dict(row)
        row.setdefault("time", time.strftime("%Y-%m-%d %H:%M:%S"))
        unknown = set(row) - set(COLUMNS)
        if unknown:
            raise KeyError(f"metrics.csv 没有这些列: {sorted(unknown)}")

        def fmt(v):
            if v is None:
                return ""
            if isinstance(v, float):
                return f"{v:.6g}"
            return v
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([fmt(row.get(c)) for c in COLUMNS])

    def last_step(self) -> int | None:
        rows = read_metrics(self.path)
        return int(rows[-1]["step"]) if rows else None

    def cum_cost(self) -> float:
        rows = read_metrics(self.path)
        for r in reversed(rows):
            if r.get("cum_cost_usd") not in (None, ""):
                return float(r["cum_cost_usd"])
        return 0.0


def read_metrics(path: Path, dedupe: bool = True) -> list[dict[str, Any]]:
    """dedupe=True：同一 step 有多行时（断点续跑会重写存档点之后的步）合并成一行，后写的非空值覆盖先写的。"""
    path = Path(path)
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k, v in list(r.items()):
            if k in ("time", "sampler") or v in (None, ""):
                r[k] = None if v in (None, "") else v
            elif k.endswith("_by_task"):
                r[k] = json.loads(v)
            else:
                try:
                    r[k] = float(v)
                except ValueError:
                    pass
    if not dedupe:
        return rows
    merged: dict[int, dict[str, Any]] = {}
    for r in rows:
        s = int(r["step"])
        if s in merged:
            merged[s].update({k: v for k, v in r.items() if v is not None})
        else:
            merged[s] = dict(r)
    return [merged[s] for s in sorted(merged)]
