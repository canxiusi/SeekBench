"""读 manifest.json（runner/build_manifest.py 产出），把 train/holdout/all/逗号列表展开成 task_id 列表。"""
from __future__ import annotations

import json
from pathlib import Path

from train.common.runner import RL_ROOT

DEFAULT_MANIFEST = RL_ROOT / "manifest.json"


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def resolve_tasks(spec: str, manifest: dict) -> list[str]:
    """与 run_rollouts.py 的 load_tasks 同一套规则：逗号分隔，train/holdout/all 是关键字。"""
    tasks = manifest["tasks"]
    by_id = {t["task_id"]: t for t in tasks}
    out: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if part in ("train", "holdout"):
            out += [t["task_id"] for t in tasks if t["split"] == part]
        elif part == "all":
            out += [t["task_id"] for t in tasks]
        elif part in by_id:
            out.append(part)
        else:
            raise SystemExit(f"未知任务 {part}（manifest 里没有）")
    seen: set[str] = set()
    return [t for t in out if not (t in seen or seen.add(t))]


def check_disjoint(train: list[str], holdout: list[str]) -> None:
    both = set(train) & set(holdout)
    if both:
        raise SystemExit(f"holdout 题混进了训练集: {sorted(both)}")
