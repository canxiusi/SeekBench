"""OpenAI chat 消息 -> tinker-cookbook renderer -> token 序列 + 训练掩码。

为什么要自己渲染：rollout 走的是 Tinker 的 OpenAI 兼容端点，拿回来的是文本消息，不是 token。
文档 tinker/compatible-apis/openai：「/chat/completions … the server renders them with the model's
default Hugging Face chat template」。训练侧用 cookbook 的 renderer 重建同一串 token；cookbook
renderers/README.md 把「build_generation_prompt 与 HF apply_chat_template 逐 token 一致」列为
renderer 的测试性质。check_render.py 会在真实数据上逐请求核对这一点，开训前必跑。

两种构造方式（--datum-source）：

capture（默认，有 capture.jsonl 时用）
    run_rollouts.py 的抓取代理逐请求保存了 opencode 发给端点的原文（system/tools/messages 全量）
    和端点实际生成的 assistant 消息。对每个请求 t：
        ob_t = renderer.build_generation_prompt(请求 t 的消息)          模型在第 t 步真正看到的 prompt
        ac_t = render(请求 t 的消息 + 生成消息)[len(ob_t):]              模型在第 t 步生成的部分
    再按 cookbook rl/data_processing.trajectory_to_data 的规则合并：若 ob_{t+1} 以
    ob_t + ac_t 为前缀，就续在同一条序列上（只多算新增的 tool 结果）；否则另起一条 datum。
    这样每个 assistant token 都是在它当时真实的上下文里被训练的。代价：如果 agent 回传历史时
    丢了推理内容，前缀关系会断，每轮各成一条 datum，训练 token 数 ≈ 各轮上下文之和（见 train/estimate_cost.py）。

messages（退路，没有 capture.jsonl 时）
    对整条最终对话 build_supervised_example(..., ALL_ASSISTANT_MESSAGES)，一条 rollout 一条 datum。
    renderer 用 qwen3_5_preserve_thinking（历史保留推理，cookbook 说明这是多轮 RL 用的配置）。
    近似：若 agent 实际没回传推理，后面各轮训练时看到的上下文比采样时多了前面的推理。

renderer 名字默认取 cookbook model_info.get_recommended_renderer_name(base_model)；
Qwen3.6-35B-A3B 对应 "qwen3_5"（model_info.py：Qwen3.6 与 Qwen3.5 共用 tokenizer/模板）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from tinker_cookbook.renderers import Message, Renderer, ToolCall, ToolSpec, TrainOnWhat


# ---------------------------------------------------------------------------
# OpenAI dict -> cookbook Message（类型定义见 tinker_cookbook/renderers/base.py: Message/ToolCall/ToolSpec）
# ---------------------------------------------------------------------------

def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in (None, "text"))
    return str(content)


def to_renderer_message(m: dict[str, Any]) -> Message:
    role = m["role"]
    if role == "assistant":
        parts: list[dict] = []
        reasoning = m.get("reasoning_content") or m.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            parts.append({"type": "thinking", "thinking": reasoning})
        text = _text_of(m.get("content"))
        if text:
            parts.append({"type": "text", "text": text})
        msg: Message = {"role": "assistant", "content": parts if parts else ""}
        calls = []
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments", "")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            calls.append(ToolCall(function=ToolCall.FunctionBody(name=fn.get("name", ""), arguments=args),
                                  id=tc.get("id")))
        if calls:
            msg["tool_calls"] = calls
        return msg
    if role == "tool":
        msg = {"role": "tool", "content": _text_of(m.get("content"))}
        if m.get("tool_call_id"):
            msg["tool_call_id"] = m["tool_call_id"]
        if m.get("name"):
            msg["name"] = m["name"]
        return msg
    return {"role": role, "content": _text_of(m.get("content"))}


def tools_to_specs(tools: list[dict] | None) -> list[ToolSpec]:
    """注意：这里故意原样返回 OpenAI 形态的工具声明 {"type":"function","function":{...}}，
    而不是 cookbook ToolSpec 的 {"name","description","parameters"}。

    Qwen3.5 的 create_conversation_prefix_with_tools 对每个工具做 json.dumps(tool) 写进 system；
    HF 模板（端点侧）写的是请求里收到的原始工具对象。dry-run 用真实 Qwen3.6 tokenizer 实测：
    传 ToolSpec 形态时 system 段第 20 个 token 起就和 HF 不一致，传原始对象才一致。
    """
    return [dict(t) for t in tools or []]  # type: ignore[misc]


def prepare_conversation(renderer: Renderer, messages: list[dict], tools: list[dict] | None) -> list[Message]:
    """转换消息；有 tools 时用 renderer.create_conversation_prefix_with_tools 把工具声明并入 system，
    这对应 HF 模板在 apply_chat_template(tools=...) 时的做法（Qwen3.5 的实现见 renderers/qwen3_5.py）。"""
    msgs = [to_renderer_message(m) for m in messages]
    specs = tools_to_specs(tools)
    if specs:
        sys_prompt = ""
        if msgs and msgs[0]["role"] == "system":
            sys_prompt = _text_of(msgs[0]["content"])
            msgs = msgs[1:]
        msgs = list(renderer.create_conversation_prefix_with_tools(specs, system_prompt=sys_prompt)) + msgs
    return msgs


# ---------------------------------------------------------------------------
# token 序列构造
# ---------------------------------------------------------------------------

@dataclass
class Seq:
    """一条训练序列（未移位）：tokens 全长，mask[i]=1 表示 tokens[i] 是模型生成、要训练的 token。"""
    tokens: list[int]
    mask: list[float]


@dataclass
class BuildStats:
    n_requests: int = 0
    n_seqs: int = 0
    n_prefix_breaks: int = 0
    n_action_mismatch: int = 0  # ob 不是 render(ob+gen) 的前缀（renderer 自身不一致），这一轮跳过


def transitions_from_capture(renderer: Renderer, requests: list[dict], st: BuildStats) -> list[tuple[list[int], list[int], list[float]]]:
    """每个请求 -> (ob_tokens, ac_tokens, ac_mask)。"""
    out = []
    for rec in requests:
        req = rec.get("request") or {}
        gen = (rec.get("response") or {}).get("message")
        if not gen or (rec.get("status") or 0) >= 400:
            continue
        st.n_requests += 1
        conv = prepare_conversation(renderer, req.get("messages") or [], req.get("tools"))
        ob = renderer.build_generation_prompt(conv).to_ints()
        mi, w = renderer.build_supervised_example(conv + [to_renderer_message(gen)],
                                                  train_on_what=TrainOnWhat.LAST_ASSISTANT_MESSAGE)
        full = mi.to_ints()
        if full[: len(ob)] != ob:
            st.n_action_mismatch += 1
            continue
        out.append((ob, full[len(ob):], [float(x) for x in w.tolist()[len(ob):]]))
    return out


def merge_transitions(trans: list[tuple[list[int], list[int], list[float]]], st: BuildStats) -> list[Seq]:
    """与 cookbook rl/data_processing.trajectory_to_data 相同的合并规则（前缀延伸则合并，否则新开）。"""
    seqs: list[Seq] = []
    cur_t: list[int] = []
    cur_m: list[float] = []
    for ob, ac, acm in trans:
        if not cur_t:
            delta = ob
        elif ob[: len(cur_t)] == cur_t:
            delta = ob[len(cur_t):]
        else:
            st.n_prefix_breaks += 1
            seqs.append(Seq(cur_t, cur_m))
            cur_t, cur_m, delta = [], [], ob
        cur_t = cur_t + delta + ac
        cur_m = cur_m + [0.0] * len(delta) + acm
    if cur_t:
        seqs.append(Seq(cur_t, cur_m))
    st.n_seqs += len(seqs)
    return seqs


def transitions_from_messages(renderer: Renderer, messages: list[dict], tools: list[dict] | None,
                              st: BuildStats) -> list[tuple[list[int], list[int], list[float]]]:
    """把一条完整对话按 assistant 消息逐轮拆成 (ob_tokens, ac_tokens, ac_mask)，口径同
    transitions_from_capture，只是「每一轮的 prompt」是从消息列表重建的，而不是来自 capture.jsonl。

    为什么需要这条路（SFT 用，sft_tinker.py --datum-source per-turn）：
    cookbook 的 build_supervised_example(..., ALL_ASSISTANT_MESSAGES) 在 renderer 不满足
    extension property 时会打警告——「earlier assistant messages in the conversation see a
    different token prefix than what build_generation_prompt would produce at that turn.
    You should instead create separate conversations for each assistant message and call
    build_supervised_example with train_on_what=LAST_ASSISTANT_MESSAGE for each one」
    （renderers/base.py 的 build_supervised_example；qwen3_5_preserve_thinking 实测
    has_extension_property=False）。本函数就是它说的那种构造：对第 i 条 assistant 消息，
    ob = build_generation_prompt(conv[:i])，ac = render(conv[:i+1]) 去掉 ob 前缀的部分。
    再交给 merge_transitions 按前缀关系合并：真能延伸就合回一条序列（token 数和 datum 数都不变），
    延伸不了才拆成多条——拆了几条、多花多少 token，sft_tinker.py --inspect 会直接报出来。
    """
    conv = prepare_conversation(renderer, messages, tools)
    out = []
    for i, m in enumerate(conv):
        if m.get("role") != "assistant":
            continue
        st.n_requests += 1
        ob = renderer.build_generation_prompt(conv[:i]).to_ints()
        mi, w = renderer.build_supervised_example(conv[: i + 1],
                                                  train_on_what=TrainOnWhat.LAST_ASSISTANT_MESSAGE)
        full = mi.to_ints()
        if full[: len(ob)] != ob:
            st.n_action_mismatch += 1
            continue
        out.append((ob, full[len(ob):], [float(x) for x in w.tolist()[len(ob):]]))
    return out


def seqs_from_messages(renderer: Renderer, messages: list[dict], tools: list[dict] | None, st: BuildStats) -> list[Seq]:
    conv = prepare_conversation(renderer, messages, tools)
    mi, w = renderer.build_supervised_example(conv, train_on_what=TrainOnWhat.ALL_ASSISTANT_MESSAGES)
    st.n_seqs += 1
    return [Seq(mi.to_ints(), [float(x) for x in w.tolist()])]


def _args_as_dict(messages: list[dict]) -> list[dict]:
    """HF 的 Qwen3.5 模板要求 tool_calls[].function.arguments 是 dict（字符串会报
    "Can only get item pairs from a mapping"，dry-run 实测）。OpenAI 协议里它是 JSON 字符串，
    所以端点在套模板前必然先 json.loads 一次（vLLM 的做法；Tinker 端点的实现未公开，见 TODO）。"""
    out = []
    for m in messages:
        if m.get("tool_calls"):
            m = dict(m)
            calls = []
            for tc in m["tool_calls"]:
                tc = json.loads(json.dumps(tc))
                a = (tc.get("function") or {}).get("arguments")
                if isinstance(a, str):
                    try:
                        tc["function"]["arguments"] = json.loads(a) if a.strip() else {}
                    except json.JSONDecodeError:
                        pass
                calls.append(tc)
            m["tool_calls"] = calls
        out.append(m)
    return out


def hf_generation_prompt(tokenizer, messages: list[dict], tools: list[dict] | None) -> list[int]:
    """端点那一侧的渲染：HF apply_chat_template(add_generation_prompt=True)。只用于核对。"""
    out = tokenizer.apply_chat_template(_args_as_dict(messages), tools=tools or None, add_generation_prompt=True,
                                        tokenize=True, return_dict=False)
    if isinstance(out, dict) or hasattr(out, "input_ids"):
        out = out["input_ids"]
    if out and isinstance(out[0], list):
        out = out[0]
    return list(out)
