#!/usr/bin/env python3
"""读 metrics.csv，按规则打印异常提示。只提示，不停训练。

  python monitor/alerts.py runs/<run>/metrics.csv            # 看一遍
  python monitor/alerts.py runs/<run>/metrics.csv --watch 600 # 每 10 分钟看一次（只打印新出现的）

训练循环每步结束后也会调用 check_alerts() 打到日志里。

规则（阈值都可用参数改）：
  R1 奖励单步跳升   train_reward_mean 比上一步高出 > --jump（默认 0.25）。
                    小组（8 题 x 4 次）里单步大跳更可能是钻判分空子或判分环境变化，先抽轨迹看。
  R2 holdout 连降   holdout_reward_mean 连续 --holdout-drops 次（默认 2）严格下降。
  R3 检索暴涨不涨分 最近 --window 步（默认 3）平均检索调用数是之前同长窗口的 > --search-ratio 倍
                    （默认 1.5，且至少多 2 次），而训练奖励涨幅 <= --reward-flat（默认 0.02）。
  R4 出错率升高     env_error_rate > --err-abs（默认 0.15），或比此前各步中位数高出 > --err-rise（默认 0.10）。
                    env_error 不进训练，但比例高说明 Harbor 侧有问题，样本在变少、也可能有偏。
  R5 采样/训练分布偏离  kl_sample_train_v2 > --kl（默认 0.01）。这项本应接近 0：
                    Tinker 后端的采样 logprob 是用同一份 sampler 权重对同一串 token 重算的，
                    偏大说明 renderer 渲染出的 token 与端点实际采样的不一致（先跑 check_render.py）。
  R6 没有信号       n_groups_with_signal == 0（所有题组内同分），这一步没有梯度。
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from monitor.metrics import read_metrics  # noqa: E402

DEFAULTS = dict(jump=0.25, holdout_drops=2, window=3, search_ratio=1.5, reward_flat=0.02,
                err_abs=0.15, err_rise=0.10, kl=0.01)


def _v(r, k):
    v = r.get(k)
    return v if isinstance(v, float) else None


def check_alerts(rows: list[dict], **kw) -> list[tuple[int, str, str]]:
    """返回 [(step, rule, message)]，按 step 排序。"""
    c = {**DEFAULTS, **{k: v for k, v in kw.items() if v is not None}}
    out: list[tuple[int, str, str]] = []
    steps = [int(r["step"]) for r in rows]

    # R1
    prev = None
    for r in rows:
        cur = _v(r, "train_reward_mean")
        if cur is not None and prev is not None and cur - prev > c["jump"]:
            out.append((int(r["step"]), "R1 奖励单步跳升",
                        f"train_reward_mean {prev:.3f} -> {cur:.3f}（+{cur - prev:.3f} > {c['jump']}），抽几条新通过的轨迹看是否钻空子"))
        if cur is not None:
            prev = cur

    # R2
    ho = [(int(r["step"]), _v(r, "holdout_reward_mean")) for r in rows if _v(r, "holdout_reward_mean") is not None]
    run = 0
    for i in range(1, len(ho)):
        run = run + 1 if ho[i][1] < ho[i - 1][1] else 0
        if run >= c["holdout_drops"]:
            seq = " -> ".join(f"{v:.3f}" for _, v in ho[i - run: i + 1])
            out.append((ho[i][0], "R2 holdout 连续下降", f"holdout_reward_mean 连续 {run} 次下降：{seq}"))

    # R3
    w = int(c["window"])
    for i in range(2 * w - 1, len(rows)):
        a, b = rows[i - 2 * w + 1: i - w + 1], rows[i - w + 1: i + 1]
        sa = [x for x in (_v(r, "mean_search_calls") for r in a) if x is not None]
        sb = [x for x in (_v(r, "mean_search_calls") for r in b) if x is not None]
        ra = [x for x in (_v(r, "train_reward_mean") for r in a) if x is not None]
        rb = [x for x in (_v(r, "train_reward_mean") for r in b) if x is not None]
        if not (sa and sb and ra and rb):
            continue
        ma, mb = statistics.mean(sa), statistics.mean(sb)
        if mb > c["search_ratio"] * max(ma, 1e-9) and mb - ma >= 2 and statistics.mean(rb) - statistics.mean(ra) <= c["reward_flat"]:
            out.append((steps[i], "R3 检索暴涨但奖励不涨",
                        f"近 {w} 步平均检索 {mb:.1f} 次 vs 之前 {ma:.1f} 次，奖励 {statistics.mean(ra):.3f} -> {statistics.mean(rb):.3f}"))

    # R4
    errs: list[float] = []
    for r in rows:
        e = _v(r, "env_error_rate")
        if e is None:
            continue
        med = statistics.median(errs) if errs else None
        if e > c["err_abs"]:
            out.append((int(r["step"]), "R4 出错率升高", f"env_error_rate={e:.2%} > {c['err_abs']:.0%}，查 Harbor/判分环境"))
        elif med is not None and e - med > c["err_rise"]:
            out.append((int(r["step"]), "R4 出错率升高", f"env_error_rate={e:.2%}，此前中位数 {med:.2%}"))
        errs.append(e)

    # R5
    for r in rows:
        k = _v(r, "kl_sample_train_v2")
        if k is not None and k > c["kl"]:
            out.append((int(r["step"]), "R5 采样/训练分布偏离",
                        f"kl_sample_train_v2={k:.4f} > {c['kl']}；先跑 train/tinker/check_render.py 核对渲染"))

    # R6
    for r in rows:
        g = _v(r, "n_groups_with_signal")
        if g is not None and g == 0:
            out.append((int(r["step"]), "R6 本步没有梯度信号", "所有题组内奖励相同，本步未更新参数"))

    out.sort(key=lambda x: (x[0], x[1]))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("metrics", type=Path)
    for k, v in DEFAULTS.items():
        ap.add_argument("--" + k.replace("_", "-"), type=type(v), default=None, help=f"默认 {v}")
    ap.add_argument("--watch", type=int, default=0, help="每隔多少秒重读一次；0=只看一遍")
    a = ap.parse_args()
    kw = {k: getattr(a, k) for k in DEFAULTS}
    seen: set = set()
    while True:
        alerts = check_alerts(read_metrics(a.metrics), **kw)
        new = [x for x in alerts if x not in seen]
        for step, rule, msg in new:
            print(f"[ALERT] step {step:>4}  {rule}：{msg}", flush=True)
        seen.update(new)
        if not a.watch:
            if not alerts:
                print("没有异常。")
            break
        time.sleep(a.watch)


if __name__ == "__main__":
    main()
