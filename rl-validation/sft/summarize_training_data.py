"""Print a CSV inventory of SFT inputs without emitting any messages."""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path


HOLDOUT = {
    "asyncpg-pool-init-size-migration",
    "hono-cache-purge-key-format",
    "stripe-v23-checkout-payment-method-types",
}


def summarize(path):
    digest = hashlib.sha256()
    tasks = set()
    rows = turns = enabled = search_turns = holdout_rows = 0
    with path.open("rb") as stream:
        for line_no, line in enumerate(stream, 1):
            digest.update(line)
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                task = row["task_id"].removeprefix("10-29-")
                tasks.add(task)
                rows += 1
                holdout_rows += task in HOLDOUT
                for message in row["messages"]:
                    if message["role"] != "assistant":
                        continue
                    turns += 1
                    train = message.get("train", True)
                    if type(train) is not bool:
                        raise ValueError("expected a boolean train flag")
                    if train:
                        enabled += 1
                        search_turns += any(
                            call["function"]["name"] == "websearch_search"
                            for call in message.get("tool_calls") or []
                        )
            except (ValueError, TypeError, AttributeError, KeyError) as error:
                raise ValueError(f"{path}, line {line_no}: {error}") from error
    return (path.parent.name, rows, len(tasks), turns, enabled, search_turns,
            holdout_rows, digest.hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, metavar="train.jsonl")
    args = parser.parse_args()
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("input", "trajectories", "tasks", "assistant_turns", "enabled_turns",
                     "enabled_search_turns", "heldout_rows", "sha256"))
    for path in args.inputs:
        writer.writerow(summarize(path))
