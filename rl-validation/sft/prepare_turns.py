"""Serialize parallel tool calls or select the assistant turns used for search-focused SFT."""

import argparse
import json
from pathlib import Path


def serialize(messages):
    result = []
    i = 0
    while i < len(messages):
        message = messages[i]
        i += 1
        calls = message.get("tool_calls") or []
        annotated = bool((message.get("reasoning_content") or "").strip())
        if message["role"] != "assistant" or len(calls) <= 1:
            if message["role"] == "assistant" and not annotated:
                message = {**message, "train": False}
            result.append(message)
            continue

        replies = {}
        while i < len(messages) and messages[i]["role"] == "tool":
            reply = messages[i]
            if reply["tool_call_id"] in replies:
                raise ValueError("duplicate reply to a parallel tool call")
            replies[reply["tool_call_id"]] = reply
            i += 1
        call_ids = [call["id"] for call in calls]
        if len(call_ids) != len(set(call_ids)) or set(call_ids) != replies.keys():
            raise ValueError("parallel tool calls must each have one matching reply")
        for index, call in enumerate(calls):
            turn = {"role": "assistant", "content": message.get("content", "") if index == 0 else "",
                    "tool_calls": [call]}
            if index == 0 and annotated:
                turn["reasoning_content"] = message["reasoning_content"]
                if "train" in message:
                    turn["train"] = message["train"]
            else:
                turn["train"] = False
            result.extend((turn, replies[call["id"]]))
    return result


def select_search(messages, limit):
    selected = False
    for message in messages:
        if message["role"] != "assistant":
            continue
        calls = message.get("tool_calls") or []
        if len(calls) > 1:
            raise ValueError("serialize parallel calls before selecting search turns")
        annotation = message.get("reasoning_content") or ""
        train = (bool(annotation.strip()) and (limit is None or len(annotation) <= limit)
                 and any(c["function"]["name"] == "websearch_search" for c in calls))
        message["train"] = train
        selected |= train
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("serialize", "search"))
    parser.add_argument("input", type=Path)
    parser.add_argument("--max-annotation-chars", type=int)
    args = parser.parse_args()
    if args.max_annotation_chars is not None and (args.stage != "search" or args.max_annotation_chars < 0):
        parser.error("the length limit must be nonnegative and applies to the search stage")
    with args.input.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if args.stage == "serialize":
                    row["messages"] = serialize(row["messages"])
                elif not select_search(row["messages"], args.max_annotation_chars):
                    continue
            except (ValueError, TypeError, AttributeError, KeyError) as error:
                parser.exit(1, f"{args.input}, line {number}: {error}\n")
            print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
