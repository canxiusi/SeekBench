"""--dry-run 用的假 Tinker 客户端：方法名、参数、返回值形状照抄真实 SDK（tinker 0.36.0，本机已 import 核对签名）。

只模拟远端；Datum / ModelInput / AdamParams / TensorData 用的是真实的 tinker.types，
所以 dry-run 能查出 datum 构造错误（字段名、长度不齐、RL loss 多带了 key 等）。

对照的真实签名（inspect.signature 实测）：
  ServiceClient.create_lora_training_client_async(base_model, rank=32, seed=None, train_mlp=True, ...)
  ServiceClient.create_training_client_from_state_with_optimizer_async(path, base_model=None, ...)
  ServiceClient.create_sampling_client(model_path=None, base_model=None, ...)
  TrainingClient.forward_async(data, loss_fn, loss_fn_config=None) -> APIFuture[ForwardBackwardOutput]
  TrainingClient.forward_backward_async(data, loss_fn, loss_fn_config=None) -> APIFuture[ForwardBackwardOutput]
  TrainingClient.optim_step_async(optim_params=None, *, adam_params=None) -> APIFuture[OptimStepResponse]
  TrainingClient.save_weights_for_sampler_async(name, ttl_seconds=None, user_metadata=None) -> APIFuture[...]
  TrainingClient.save_state_async(name, ttl_seconds=None, overwrite=False, user_metadata=None) -> APIFuture[...]
  TrainingClient.create_sampling_client(model_path, retry_config=None, record_stability_info=False)
  TrainingClient.get_tokenizer()
  SamplingClient.compute_logprobs_async(prompt, prompt_logprobs_last_n=None) -> list[float | None]
"""
from __future__ import annotations

import hashlib
import math
from types import SimpleNamespace

import torch

import tinker
from tinker import types

RL_LOSS_KEYS = {"target_tokens", "logprobs", "advantages"}  # 文档 tinker/losses：RL loss 只接受这三个 key
# 监督 loss（SFT）的 key 不一样：cookbook supervised/common.py:datum_from_model_input_weights
# 产出的 loss_fn_inputs 只有这两个。sft_tinker.py 走这条路。
SFT_LOSS_KEYS = {"target_tokens", "weights"}
RL_LOSS_FNS = ("importance_sampling", "ppo", "cispo", "dro")
SFT_LOSS_FNS = ("cross_entropy",)


class _Future:
    def __init__(self, value):
        self._v = value

    async def result_async(self):
        return self._v

    def result(self):
        return self._v


def _fake_lp(tok: int, pos: int, salt: str) -> float:
    h = int(hashlib.md5(f"{salt}|{tok}|{pos}".encode()).hexdigest()[:6], 16)
    return -0.02 - 3.0 * (h / 0xFFFFFF) ** 3


class FakeSamplingClient:
    def __init__(self, path: str):
        self.path = path
        # sft_tinker.py --holdout-mode sampler 每次评估都存一份名为 sft-eval-<step> 的权重。
        # 只对这种路径按 step 把 logprob 调好一点，这样 dry-run 的 holdout_nll 曲线会动，
        # 能顺带验证 metrics 列和 plot.py 的 SFT 面板。RL 用的 step-XXXX 路径行为不变。
        self.sft_step = None
        if "sft-eval-" in path:
            self.sft_step = int(path.rsplit("sft-eval-", 1)[1].split("/")[0])

    async def compute_logprobs_async(self, prompt: types.ModelInput, prompt_logprobs_last_n=None):
        toks = prompt.to_ints()
        salt = "base" if self.path.startswith("base:") else "q"  # 参考模型与当前 sampler 给出不同的 logprob
        # held-out 比 train 降得慢，并且后期回升一点（模拟过拟合，让 plot 的两条线能看出差别）
        scale = 1.0
        if self.sft_step is not None:
            s = self.sft_step
            scale = 1.0 / (1.0 + 0.05 * s) + 0.004 * max(0, s - 20)
        return [None] + [scale * _fake_lp(t, i, salt) for i, t in enumerate(toks[1:], 1)]


class FakeTrainingClient:
    def __init__(self, base_model: str, rank: int, start_step: int = 0, tokenizer=None):
        self.base_model, self.rank, self.n_optim = base_model, rank, start_step
        self._tok = tokenizer
        self.run = "fake-run-0000:train:0"
        self.pending_grad = False

    def get_tokenizer(self):
        if self._tok is None:
            from tinker_cookbook.tokenizer_utils import get_tokenizer
            self._tok = get_tokenizer(self.base_model)
        return self._tok

    async def save_weights_for_sampler_async(self, name, ttl_seconds=None, user_metadata=None):
        return _Future(SimpleNamespace(path=f"tinker://{self.run}/sampler_weights/{name}"))

    async def save_state_async(self, name, ttl_seconds=None, overwrite=False, user_metadata=None):
        return _Future(SimpleNamespace(path=f"tinker://{self.run}/weights/{name}"))

    def create_sampling_client(self, model_path, retry_config=None, record_stability_info=False):
        return FakeSamplingClient(model_path)

    async def forward_async(self, data, loss_fn, loss_fn_config=None):
        """只前向、不累积梯度（SDK 0.36.0 有这个方法，签名 inspect 核对过）。
        sft_tinker.py --holdout-mode forward 走这条路算 held-out loss。"""
        outs, loss = self._score(data, loss_fn)
        return _Future(SimpleNamespace(loss_fn_outputs=outs, metrics={"loss:sum": loss}))

    def _score_sft(self, data):
        """cross_entropy：loss_fn_inputs 只有 {target_tokens, weights}，返回每个 token 的 logprob。

        假的 logprob 随 optim_step 次数单调变好（1/(1+0.15*n)），这样 dry-run 出来的
        train_nll / holdout_nll 曲线是下降的，可以顺带验证 metrics 列和 plot.py 的 SFT 面板。
        数值本身没有意义。"""
        outs, loss = [], 0.0
        scale = 1.0 / (1.0 + 0.15 * self.n_optim)
        for d in data:
            assert isinstance(d, types.Datum), type(d)
            keys = set(d.loss_fn_inputs)
            assert keys == SFT_LOSS_KEYS, f"cross_entropy 只接受 {SFT_LOSS_KEYS}，收到 {keys}"
            n = d.model_input.length
            tt = d.loss_fn_inputs["target_tokens"].to_torch()
            w = d.loss_fn_inputs["weights"].to_torch()
            assert len(tt) == len(w) == n, f"target_tokens/weights/model_input 长度不齐: {n}, {len(tt)}, {len(w)}"
            lp = [scale * _fake_lp(int(t), i, "p") for i, t in enumerate(tt.tolist())]
            lp_t = tinker.TensorData.from_torch(torch.tensor(lp, dtype=torch.float32))
            loss += float(-(lp_t.to_torch() * w).sum())
            outs.append({"logprobs": lp_t})
        return outs, loss

    def _score(self, data, loss_fn):
        if loss_fn in SFT_LOSS_FNS:
            return self._score_sft(data)
        assert loss_fn in RL_LOSS_FNS, loss_fn
        outs, loss = [], 0.0
        for d in data:
            assert isinstance(d, types.Datum), type(d)
            keys = set(d.loss_fn_inputs)
            assert keys == RL_LOSS_KEYS, f"RL loss 只接受 {RL_LOSS_KEYS}，收到 {keys}"
            n = d.model_input.length
            tt = d.loss_fn_inputs["target_tokens"].to_torch()
            q = d.loss_fn_inputs["logprobs"].to_torch()
            adv = d.loss_fn_inputs["advantages"].to_torch()
            assert len(tt) == len(q) == len(adv) == n, (n, len(tt), len(q), len(adv))
            # 学习器 logprob = 采样 logprob + 很小的数值噪声（模拟 sampler/learner 数值差异）
            p = q.clone()
            for i in range(n):
                if adv[i] != 0:
                    p[i] = q[i] + 0.002 * math.sin(i + self.n_optim)
            loss += float(-(((p - q).exp()) * adv).sum())
            outs.append({"logprobs": tinker.TensorData.from_torch(p)})
        return outs, loss

    async def forward_backward_async(self, data, loss_fn, loss_fn_config=None):
        outs, loss = self._score(data, loss_fn)
        self.pending_grad = True
        return _Future(SimpleNamespace(loss_fn_outputs=outs, metrics={"loss:sum": loss}))

    async def optim_step_async(self, optim_params=None, *, adam_params=None):
        params = optim_params or adam_params
        assert isinstance(params, types.AdamParams), type(params)
        assert self.pending_grad, "optim_step 前没有 forward_backward"
        self.pending_grad = False
        self.n_optim += 1
        return _Future(SimpleNamespace(metrics={"optim/lr": params.learning_rate}))


class FakeServiceClient:
    def __init__(self, tokenizer=None):
        self._tok = tokenizer

    async def create_lora_training_client_async(self, base_model, rank=32, seed=None, train_mlp=True,
                                                train_attn=True, train_unembed=True, user_metadata=None,
                                                optimizer=None):
        return FakeTrainingClient(base_model, rank, tokenizer=self._tok)

    async def create_training_client_from_state_async(self, path, base_model=None, user_metadata=None,
                                                      weights_access_token=None, optimizer=None):
        """只装权重、不装 Adam 状态（SFT 热身 -> RL 的衔接走这条，train_tinker.py --init-from-state）。"""
        return FakeTrainingClient(base_model or "Qwen/Qwen3.6-35B-A3B:peft:262144", 32, start_step=0,
                                  tokenizer=self._tok)

    async def create_training_client_from_state_with_optimizer_async(self, path, base_model=None,
                                                                     user_metadata=None, weights_access_token=None):
        step = int(path.rstrip("/").rsplit("-", 1)[-1])
        return FakeTrainingClient(base_model or "Qwen/Qwen3.6-35B-A3B:peft:262144", 32, start_step=step,
                                  tokenizer=self._tok)

    def create_sampling_client(self, model_path=None, base_model=None, retry_config=None, record_stability_info=False):
        return FakeSamplingClient(model_path or f"base:{base_model}")
