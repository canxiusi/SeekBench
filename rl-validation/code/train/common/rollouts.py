"""读 run_rollouts.py 的输出、剔除 env_error、按题分组、算 GRPO 组内优势。

两套后端（train/tinker、train/selfhost）共用，只依赖标准库。

输入格式以 runner/run_rollouts.py 为准（runner/README.md「输出」一节）：
  <out>/rollouts.jsonl            每行一次 rollout
  <out>/rollouts/<task>/<tag>__a<k>/messages.json
      {"format": "openai-chat", "tools": [...], "messages": [...],
       "chains": [{"has_tools", "turns": [{"seq", ...}], ...}], "main_chain_index": i, ...}
  <out>/rollouts/<task>/<tag>__a<k>/capture.jsonl
      抓取代理逐请求落盘：{"seq", "request": {...opencode 发给端点的原文...},
                          "response": {"message": {...实际生成...}, "usage", ...}, "status"}
"""
from __future__ import annotations

import json
import math
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# None = 异常作答（agent 异常退出、端点报错）不进训练；设成数值 = 这类作答按该分数进训练。
# RL 想惩罚“死循环 / 撑爆上下文”时设 0：否则这类作答被剔除，模型学不到“别这样”。
EXCEPTION_REWARD: float | None = None


def set_exception_reward(v: float | None) -> None:
    global EXCEPTION_REWARD
    EXCEPTION_REWARD = v


@dataclass
class Rollout:
    raw: dict[str, Any]
    base_dir: Path  # rollouts.jsonl 所在目录，用于把远端绝对路径映射回本地

    @property
    def task_id(self) -> str:
        return self.raw["task_id"]

    @property
    def attempt(self) -> int:
        return int(self.raw.get("attempt", 0))

    @property
    def reward(self) -> float | None:
        r = self.raw.get("reward")
        if r is not None and EXCEPTION_REWARD is not None and (self.agent_exception or self.endpoint_http_errors > 0):
            return EXCEPTION_REWARD
        return None if r is None else float(r)

    @property
    def env_error(self) -> bool:
        # run_rollouts 约定：没有 reward.json（判分环境故障）记 reward=null 且 env_error=true，训练时剔除、不算 0。
        # 这里两条都认：env_error 为真，或 reward 缺失，都不进训练。
        return bool(self.raw.get("env_error")) or self.raw.get("reward") is None

    @property
    def endpoint_http_errors(self) -> int:
        return int(self.raw.get("endpoint_http_errors") or 0)

    @property
    def agent_exception(self) -> str | None:
        """Harbor 试验结果里的 exception_info 类型（如 NonZeroAgentExitCodeError）；正常结束为 None。"""
        e = self.raw.get("exception")
        return (e.get("type") or "unknown") if isinstance(e, dict) else (str(e) if e else None)

    @property
    def excluded_from_training(self) -> bool:
        # 端点故障（出错但判分仍正常跑完、通常给 0）不算模型答错，和 env_error 一起剔除。
        # agent 异常退出（模型 404、上下文超长等）时仓库往往原封不动，判分如实给出不作答基线分，
        # 这个分数不是模型的作答结果，同样剔除（RL 验证中曾有作废运行即属此类）。
        if EXCEPTION_REWARD is not None:  # 异常作答改为给固定分（通常 0）进训练，用来惩罚死循环/撑爆上下文
            return self.env_error
        return self.env_error or self.endpoint_http_errors > 0 or self.agent_exception is not None

    @property
    def n_search_calls(self) -> int:
        return int(self.raw.get("n_search_calls") or 0)

    @property
    def n_tool_calls(self) -> int:
        return int(self.raw.get("n_tool_calls") or 0)

    @property
    def n_turns(self) -> int:
        return int(self.raw.get("n_turns") or 0)

    def _local(self, p: str | None) -> Path | None:
        """messages_path 在远端是绝对路径；拉回本地后按 `rollouts/<task>/<name>/...` 的相对位置找。"""
        if not p:
            return None
        path = Path(p)
        if path.exists():
            return path
        parts = path.parts
        if "rollouts" in parts:
            i = len(parts) - 1 - list(reversed(parts)).index("rollouts")
            cand = self.base_dir.joinpath(*parts[i:])
            if cand.exists():
                return cand
        cand = self.base_dir / path.name
        return cand if cand.exists() else path

    @property
    def messages_path(self) -> Path | None:
        return self._local(self.raw.get("messages_path"))

    @property
    def rollout_dir(self) -> Path | None:
        mp = self.messages_path
        return mp.parent if mp else None

    def load_messages_doc(self) -> dict[str, Any]:
        """返回 {"messages": [...], "tools": [...] | None, ...}。兼容纯 list 格式。"""
        mp = self.messages_path
        if mp is None or not mp.exists():
            raise FileNotFoundError(f"messages file missing for {self.task_id}#{self.attempt}: {mp}")
        doc = json.loads(mp.read_text(encoding="utf-8"))
        if isinstance(doc, list):
            doc = {"messages": doc, "tools": None}
        if doc.get("tools") is None:
            side = mp.parent / "tools.json"
            if side.exists():
                doc["tools"] = json.loads(side.read_text(encoding="utf-8"))
        return doc

    def load_capture(self) -> list[dict[str, Any]]:
        """逐请求抓取记录（按 seq 排序）。没有 capture.jsonl 时返回 []。"""
        d = self.rollout_dir
        if d is None or not (d / "capture.jsonl").exists():
            return []
        recs = [json.loads(line) for line in (d / "capture.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()]
        recs.sort(key=lambda r: r.get("seq", 0))
        return recs

    def main_chain_requests(self) -> list[dict[str, Any]]:
        """只取主链（带 tools 的那条 agent 对话）上的请求；标题生成等旁路请求不训练。"""
        recs = self.load_capture()
        if not recs:
            return []
        doc = self.load_messages_doc()
        chains = doc.get("chains") or []
        idx = doc.get("main_chain_index")
        if idx is None or idx >= len(chains):
            return [r for r in recs if isinstance(r.get("request"), dict) and r["request"].get("tools")]
        seqs = {t["seq"] for t in chains[idx].get("turns", [])}
        return [r for r in recs if r.get("seq") in seqs]


def load_rollouts(jsonl: Path, tag: str | None = None) -> list[Rollout]:
    jsonl = Path(jsonl)
    out = []
    for line in jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        if tag is not None and raw.get("tag") != tag:
            continue
        out.append(Rollout(raw=raw, base_dir=jsonl.parent))
    return out


@dataclass
class GroupStats:
    n_total: int = 0
    n_env_error: int = 0
    n_endpoint_http_error: int = 0
    n_valid: int = 0
    n_groups: int = 0
    n_groups_with_signal: int = 0
    n_groups_dropped_constant: int = 0
    n_groups_dropped_small: int = 0
    per_task_pass_rate: dict[str, float] = field(default_factory=dict)
    per_task_n_valid: dict[str, int] = field(default_factory=dict)


def group_by_task(rollouts: list[Rollout]) -> "OrderedDict[str, list[Rollout]]":
    groups: OrderedDict[str, list[Rollout]] = OrderedDict()
    for r in sorted(rollouts, key=lambda x: (x.task_id, x.attempt)):
        groups.setdefault(r.task_id, []).append(r)
    return groups


def compute_advantages(
    rollouts: list[Rollout],
    *,
    normalize: str = "none",
    drop_constant: bool = True,
    min_group_size: int = 2,
) -> tuple[list[tuple[Rollout, float]], GroupStats]:
    """GRPO 组内优势。一组 = 同一道题本步的全部有效 rollout。

    - env_error / reward=null / endpoint_http_errors>0 先剔除（不算 0，端点抖动不等于模型答错）。
    - 默认只做均值中心化 A = r - mean(r)，不除标准差：Tinker cookbook 的
      rl.data_processing.compute_advantages 就是这么做的，理由见文档
      tutorials/advanced/rl-hyperparams「Group size and advantage computation」
      （Dr. GRPO：除 std 会带来难度偏置和长度偏置）。normalize="std" 可切回原始 GRPO。
    - 全组同分（全 0 或全 1）没有梯度信号，drop_constant=True 时整组丢掉
      （对应 cookbook 的 remove_constant_reward_groups）。
    """
    st = GroupStats(n_total=len(rollouts))
    valid = [r for r in rollouts if not r.excluded_from_training]
    st.n_env_error = sum(1 for r in rollouts if r.env_error)
    st.n_endpoint_http_error = sum(1 for r in rollouts if not r.env_error and r.endpoint_http_errors > 0)
    st.n_valid = len(valid)
    out: list[tuple[Rollout, float]] = []
    for tid, grp in group_by_task(valid).items():
        rewards = [r.reward for r in grp]
        st.per_task_pass_rate[tid] = sum(rewards) / len(rewards)
        st.per_task_n_valid[tid] = len(rewards)
        st.n_groups += 1
        if len(grp) < min_group_size:
            st.n_groups_dropped_small += 1
            continue
        mean = sum(rewards) / len(rewards)
        if drop_constant and all(abs(x - rewards[0]) < 1e-9 for x in rewards):
            st.n_groups_dropped_constant += 1
            continue
        st.n_groups_with_signal += 1
        if normalize == "std":
            std = math.sqrt(sum((x - mean) ** 2 for x in rewards) / len(rewards))
            advs = [(x - mean) / (std + 1e-6) for x in rewards]
        else:
            advs = [x - mean for x in rewards]
        out.extend(zip(grp, advs))
    return out, st
