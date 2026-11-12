#!/usr/bin/env python3
"""metrics.csv -> PNG 曲线。

  python monitor/plot.py runs/<run>/metrics.csv            # 输出到 runs/<run>/plots/
  python monitor/plot.py runs/<run>/metrics.csv --out x/   # 指定目录

RL 的行（有奖励、有 rollout）出两张图：
  curves.png    小多图，每个面板一个指标（同一张图不用双纵轴）：
                奖励（训练集平均 + holdout 平均，同为 0-1 刻度放一起）、平均检索调用次数、
                env_error 比例、平均轨迹长度（K token）、loss、KL(sample||train)
  per_task.png  每题通过率热力图（题 x 步），训练集与 holdout 各一块，单色蓝阶（深=通过率高）

SFT 热身的行（phase=sft，没有 rollout 也没有奖励）出一张：
  sft_curves.png  NLL（train + held-out，同一刻度放一起，看过拟合就看这张）、BPB（同）、
                  学习率、累计已训 token、后端报的 loss、每批 token 数；
                  epoch 边界画成竖线（held-out 在某个 epoch 之后开始回升 = 该停了）

默认 --mode auto：按 metrics.csv 里实际有的行决定画哪几张（两种行混在一个文件里也行）。
图上文字用英文，避免服务器缺中文字体时出现方块。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402

from monitor.metrics import read_metrics  # noqa: E402

# 配色：dataviz 参考调色板（分类色按固定顺序取，顺序不随数据变；文字用墨色，不用系列色）
SERIES = ["#2a78d6", "#eb6834"]
INK, INK2, MUTED, GRID, SURFACE = "#0b0b0b", "#52514e", "#898781", "#e1e0d9", "#fcfcfb"
SEQ = LinearSegmentedColormap.from_list("blue", ["#cde2fb", "#86b6ef", "#3987e5", "#1c5cab", "#0d366b"])


def _style(ax, title: str, ylabel: str = "") -> None:
    ax.set_facecolor(SURFACE)
    ax.set_title(title, loc="left", fontsize=10, color=INK)
    ax.set_ylabel(ylabel, fontsize=8, color=INK2)
    ax.tick_params(colors=MUTED, labelsize=8, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.6)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.spines["bottom"].set_visible(True)
    ax.spines["bottom"].set_color(GRID)


def _series(rows, key):
    pts = [(r["step"], r[key]) for r in rows if isinstance(r.get(key), float)]
    return [p[0] for p in pts], [p[1] for p in pts]


def _line(ax, rows, key, color, label=None, scale=1.0, marker=None):
    x, y = _series(rows, key)
    if not x:
        ax.text(0.5, 0.5, "no data", transform=ax.transAxes, ha="center", va="center", color=MUTED, fontsize=8)
        return
    y = [v * scale for v in y]
    ax.plot(x, y, color=color, linewidth=2, marker=marker, markersize=6 if marker else 0,
            markeredgecolor=SURFACE, markeredgewidth=1.5, label=label)
    if label:  # 直接标注在末端（系列 <= 4）
        ax.annotate(f"{label} {y[-1]:.2f}", (x[-1], y[-1]), xytext=(4, 0), textcoords="offset points",
                    fontsize=8, color=INK2, va="center")


def plot_curves(rows, out: Path) -> Path:
    fig, axes = plt.subplots(3, 2, figsize=(12, 10), facecolor=SURFACE)
    ax = axes[0, 0]
    _line(ax, rows, "train_reward_mean", SERIES[0], "train")
    _line(ax, rows, "holdout_reward_mean", SERIES[1], "holdout", marker="o")
    ax.set_ylim(-0.02, 1.02)
    _style(ax, "Mean reward (env_error excluded)", "reward")
    ax.legend(frameon=False, fontsize=8, labelcolor=INK2, loc="upper left")
    panels = [
        (axes[0, 1], "mean_search_calls", "Search tool calls per rollout", "calls", 1.0),
        (axes[1, 0], "env_error_rate", "Env-error rate (no reward.json)", "%", 100.0),
        (axes[1, 1], "mean_traj_tokens", "Mean trajectory length", "K tokens", 1e-3),
        # loss 两套后端语义不同：Tinker 是 loss:sum / forward_backward，ART 是 loss/train；标题不钉死具体来源。
        (axes[2, 0], "loss", "Loss (backend-reported training loss)", "", 1.0),
        # kl_sample_train_v2 只有 train_tinker.py 的 kl_metrics() 会写；ART 后端这张图会一直是空的。
        (axes[2, 1], "kl_sample_train_v2", "KL(sample || train), v2 estimator [Tinker only]", "", 1.0),
    ]
    for ax, key, title, yl, sc in panels:
        _line(ax, rows, key, SERIES[0], scale=sc)
        _style(ax, title, yl)
    for ax in axes[-1]:
        ax.set_xlabel("step", fontsize=8, color=INK2)
    fig.tight_layout()
    p = out / "curves.png"
    fig.savefig(p, dpi=120, facecolor=SURFACE)
    plt.close(fig)
    return p


def _epoch_marks(ax, rows) -> None:
    """epoch 变化处画一条竖线（SFT 的 held-out 通常在某个 epoch 之后开始回升）。"""
    prev = None
    for r in rows:
        e = r.get("epoch")
        if isinstance(e, float):
            if prev is not None and e != prev:
                ax.axvline(r["step"], color=GRID, linewidth=1, zorder=0)
            prev = e


def plot_sft_curves(rows, out: Path) -> Path:
    """SFT 热身曲线。rows 只传 phase=sft 的行。"""
    fig, axes = plt.subplots(3, 2, figsize=(12, 10), facecolor=SURFACE)
    ax = axes[0, 0]
    _line(ax, rows, "train_nll", SERIES[0], "train")
    _line(ax, rows, "holdout_nll", SERIES[1], "held-out", marker="o")
    _style(ax, "Mean NLL on assistant tokens (lower = better)", "nats/token")
    ax.legend(frameon=False, fontsize=8, labelcolor=INK2, loc="upper right")
    ax = axes[0, 1]
    _line(ax, rows, "train_bpb", SERIES[0], "train")
    _line(ax, rows, "holdout_bpb", SERIES[1], "held-out", marker="o")
    _style(ax, "Bits per byte (tokenizer-independent)", "bits/byte")
    ax.legend(frameon=False, fontsize=8, labelcolor=INK2, loc="upper right")
    panels = [
        (axes[1, 0], "lr", "Learning rate", "", 1.0),
        (axes[1, 1], "cum_train_tokens", "Cumulative trained tokens", "M tokens", 1e-6),
        (axes[2, 0], "loss", "Loss (backend-reported)", "", 1.0),
        (axes[2, 1], "train_tokens", "Tokens per optimizer batch", "K tokens", 1e-3),
    ]
    for a, key, title, yl, sc in panels:
        _line(a, rows, key, SERIES[0], scale=sc)
        _style(a, title, yl)
    for a in axes.flat:
        _epoch_marks(a, rows)
    for a in axes[-1]:
        a.set_xlabel("optimizer batch", fontsize=8, color=INK2)
    fig.tight_layout()
    p = out / "sft_curves.png"
    fig.savefig(p, dpi=120, facecolor=SURFACE)
    plt.close(fig)
    return p


def plot_per_task(rows, out: Path) -> Path:
    blocks = [("train_pass_rate_by_task", "Train pass rate by task"),
              ("holdout_pass_rate_by_task", "Holdout pass rate by task")]
    blocks = [(k, t) for k, t in blocks if any(isinstance(r.get(k), dict) and r[k] for r in rows)]
    fig, axes = plt.subplots(len(blocks) or 1, 1, figsize=(12, 1.2 + 0.35 * 16), facecolor=SURFACE,
                             gridspec_kw={"height_ratios": [max(1, len({t for r in rows if isinstance(r.get(k), dict)
                                                                         for t in r[k]})) for k, _ in blocks] or [1]})
    axes = [axes] if not hasattr(axes, "__len__") else list(axes)
    for ax, (key, title) in zip(axes, blocks):
        rs = [r for r in rows if isinstance(r.get(key), dict) and r[key]]
        tasks = sorted({t for r in rs for t in r[key]})
        steps = [int(r["step"]) for r in rs]
        grid = [[r[key].get(t, float("nan")) for r in rs] for t in tasks]
        im = ax.imshow(grid, aspect="auto", cmap=SEQ, vmin=0, vmax=1, interpolation="nearest")
        ax.set_yticks(range(len(tasks)), [t.replace("10-29-", "") for t in tasks], fontsize=7, color=INK2)
        ax.set_xticks(range(len(steps)), [str(s) for s in steps], fontsize=7, color=MUTED)
        ax.set_title(title, loc="left", fontsize=10, color=INK)
        ax.tick_params(length=0)
        for s in ax.spines.values():
            s.set_visible(False)
        cb = fig.colorbar(im, ax=ax, fraction=0.02, pad=0.01)
        cb.ax.tick_params(labelsize=7, colors=MUTED, length=0)
        cb.outline.set_visible(False)
    axes[-1].set_xlabel("step", fontsize=8, color=INK2)
    fig.tight_layout()
    p = out / "per_task.png"
    fig.savefig(p, dpi=120, facecolor=SURFACE)
    plt.close(fig)
    return p


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("metrics", type=Path)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--mode", default="auto", choices=["auto", "rl", "sft"],
                   help="auto=按文件里有什么行就画什么（phase=sft 的行出 sft_curves.png，RL 的行出另两张）")
    a = ap.parse_args()
    rows = read_metrics(a.metrics)
    if not rows:
        raise SystemExit(f"{a.metrics} 没有数据")
    out = a.out or a.metrics.parent / "plots"
    out.mkdir(parents=True, exist_ok=True)
    sft_rows = [r for r in rows if r.get("phase") == "sft"]
    rl_rows = [r for r in rows if r.get("phase") != "sft"]
    made = []
    if a.mode in ("auto", "sft") and sft_rows:
        made.append(plot_sft_curves(sft_rows, out))
    if a.mode == "sft" and not sft_rows:
        raise SystemExit(f"{a.metrics} 里没有 phase=sft 的行")
    if (a.mode == "rl") or (a.mode == "auto" and rl_rows):
        made += [plot_curves(rl_rows or rows, out), plot_per_task(rl_rows or rows, out)]
    for p in made:
        print(p)


if __name__ == "__main__":
    main()
