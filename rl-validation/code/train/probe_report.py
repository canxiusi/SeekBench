#!/usr/bin/env python3
"""摸底报告：基座模型每题跑 N 次（默认 8）后，看哪些题有训练信号，并给出精简方案的选题。

  python train/probe_report.py runs/<run>/probe/rollouts.jsonl [--lite-n 8]

判定（env_error 不计入分母）：
  有信号   0 < 通过率 < 1：组内有对有错，GRPO 优势非零
  全错     通过率 = 0：基座做不出来，组内无梯度，除非偶然做对
  全对     通过率 = 1：已经会了，没有可学的
  样本不足 有效次数 < N/2：多半是环境故障，先查 Harbor
精简方案选题：只从 split=train 的题里挑（holdout 题永不参与训练）。按「有信号优先，通过率离 0.5 越近越优先」排序，
取前 --lite-n 道，输出可直接粘贴的 --train-tasks 参数。
建议的开训门槛：train 题里有信号的 >= 5 道才开训；不够就先考虑 SFT 热身或换更强的基座。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from train.common.rollouts import group_by_task, load_rollouts  # noqa: E402
from train.common.tasks import load_manifest  # noqa: E402


def report(jsonl: Path, manifest_path: Path | None = None, lite_n: int = 8, min_signal: int = 5) -> dict:
    ros = load_rollouts(jsonl)
    man = load_manifest(manifest_path) if manifest_path else load_manifest()
    split = {t["task_id"]: t["split"] for t in man["tasks"]}
    rows = []
    for tid, grp in group_by_task(ros).items():
        valid = [r for r in grp if not r.excluded_from_training]
        n, k = len(valid), sum(r.reward for r in valid)
        p = k / n if n else float("nan")
        if n < max(2, len(grp) / 2):
            cls = "样本不足"
        elif 0 < p < 1:
            cls = "有信号"
        elif p == 0:
            cls = "全错"
        else:
            cls = "全对"
        srch = sum(r.n_search_calls for r in valid) / n if n else 0
        rows.append(dict(task=tid, split=split.get(tid, "?"), n=n, n_all=len(grp), k=int(k), p=p, cls=cls, search=srch))
    rows.sort(key=lambda r: (r["split"], r["task"]))
    print(f"{'task':<48} {'split':<8} {'通过':>7} {'env_err':>7} {'检索/条':>7}  判定")
    for r in rows:
        print(f"{r['task']:<48} {r['split']:<8} {r['k']:>3}/{r['n']:<3} {r['n_all'] - r['n']:>7} {r['search']:>7.1f}  {r['cls']}")
    train_sig = [r for r in rows if r["split"] == "train" and r["cls"] == "有信号"]
    ranked = sorted([r for r in rows if r["split"] == "train" and r["cls"] != "样本不足"],
                    key=lambda r: (r["cls"] != "有信号", abs(r["p"] - 0.5)))
    lite = [r["task"] for r in ranked[:lite_n]]
    n_all = sum(r["n_all"] for r in rows)
    n_err = sum(r["n_all"] - r["n"] for r in rows)
    print(f"\n总计 {n_all} 条，env_error {n_err}（{n_err / max(n_all, 1):.1%}）；train 题有信号 {len(train_sig)} 道")
    ok = len(train_sig) >= min_signal
    print(("可以开训" if ok else f"有信号的 train 题不足 {min_signal} 道，先别开训（可先做 SFT 热身或换更强的基座）"))
    print(f"精简方案 --train-tasks {','.join(lite)}")
    return {"rows": rows, "lite": lite, "n_signal": len(train_sig), "ok": ok}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("rollouts", type=Path)
    ap.add_argument("--manifest", type=Path, default=None)
    ap.add_argument("--lite-n", type=int, default=8)
    ap.add_argument("--min-signal", type=int, default=5)
    a = ap.parse_args()
    r = report(a.rollouts, a.manifest, a.lite_n, a.min_signal)
    sys.exit(0 if r["ok"] else 3)


if __name__ == "__main__":
    main()
