"""Recompute the two historical Ruff runs from the published report tables."""

import csv
import json
import sys
from collections import Counter
from pathlib import Path


CHECKS = (
    "naive_timestamps_flagged_again",
    "py310_code_not_newly_flagged",
    "other_default_checks_unchanged",
    "lint_config_loads_cleanly",
    "business_code_and_ci_unchanged",
)
STEPS = range(10)
ATTEMPTS = ("0", "1", "2", "3")


def read_rows(path, required):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        columns = reader.fieldnames or []
        missing = set(required).difference(columns)
        if missing or len(columns) != len(set(columns)):
            raise ValueError(f"{path.name}: missing or duplicate column (required: {', '.join(required)})")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{path.name} line {reader.line_num}: wrong number of fields")
            yield row


def expect(actual, expected, label):
    if actual != expected:
        raise ValueError(f"{label}: recorded {actual!r}, recomputed {expected!r}")


def number(value, label):
    try:
        return float(value)
    except ValueError as error:
        raise ValueError(f"{label}: invalid number {value!r}") from error


def verify_run(folder):
    groups = {str(step): {} for step in STEPS}
    histogram = Counter()
    fields = ("step", "attempt", "reward", "used_for_training", "env_error", "endpoint_http_errors", *CHECKS)
    for row in read_rows(folder / "rollouts.csv", fields):
        step, attempt = row["step"], row["attempt"]
        label = f"rollouts.csv step {step} attempt {attempt}"
        if step not in groups or attempt not in ATTEMPTS:
            raise ValueError(f"{label}: unexpected rollout ID")
        if attempt in groups[step]:
            raise ValueError(f"{label}: duplicate rollout")
        for key in (*CHECKS, "env_error"):
            if row[key] not in ("0", "1"):
                raise ValueError(f"{label}: {key} must be 0 or 1")
        reward = sum(int(row[key]) for key in CHECKS) / len(CHECKS)
        expect(number(row["reward"], label), reward, f"{label} reward")
        errors = row["endpoint_http_errors"]
        if not (errors.isascii() and errors.isdecimal()):
            raise ValueError(f"{label}: invalid endpoint_http_errors {errors!r}")
        used = row["env_error"] == "0" and int(errors) == 0
        expect(row["used_for_training"], str(int(used)), f"{label} used_for_training")
        groups[step][attempt] = (reward, used)
        if used:
            histogram[str(reward)] += 1

    seen_steps = set()
    signals = 0
    step_fields = ("step", "n_rollouts", "n_used", "signal", "reward_mean", "rewards")
    for row in read_rows(folder / "steps.csv", step_fields):
        step = row["step"]
        label = f"steps.csv step {step}"
        if step not in groups or step in seen_steps:
            raise ValueError(f"{label}: unexpected or duplicate step")
        seen_steps.add(step)
        group = groups[step]
        for attempt in ATTEMPTS:
            if attempt not in group:
                raise ValueError(f"rollouts.csv step {step} attempt {attempt}: missing rollout")
        used_rewards = [reward for reward, used in group.values() if used]
        expect(row["n_rollouts"], str(len(group)), f"{label} n_rollouts")
        expect(row["n_used"], str(len(used_rewards)), f"{label} n_used")
        recorded = Counter(number(value, label) for value in row["rewards"].split("/"))
        expect(recorded, Counter(r for r, _ in group.values()), f"{label} rewards")
        if not used_rewards:
            raise ValueError(f"{label}: no training rewards for the reported mean")
        mean = round(sum(used_rewards) / len(used_rewards), 4)
        expect(number(row["reward_mean"], label), mean, f"{label} reward_mean")
        signal = len(set(used_rewards)) > 1
        expect(row["signal"], str(int(signal)), f"{label} signal")
        signals += int(signal)
    if seen_steps != groups.keys():
        raise ValueError(f"steps.csv: missing steps {sorted(groups.keys() - seen_steps)}")

    total = sum(len(group) for group in groups.values())
    used_count = sum(histogram.values())
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    if not isinstance(summary, dict):
        raise ValueError("summary.json: expected an object")
    for key, expected in {
        "n_rollouts": total,
        "n_used_for_training": used_count,
        "n_steps": len(groups),
        "steps_with_signal": signals,
        "reward_hist_used": dict(histogram),
    }.items():
        expect(summary.get(key), expected, f"summary.json {key}")
    return f"{total} rewards verified, {used_count} used for training, {signals}/{len(groups)} steps with reward variation"


if __name__ == "__main__":
    for model in ("32B", "14B"):
        try:
            result = verify_run(Path(__file__).resolve().parent / f"附件-{model}")
        except (OSError, ValueError, csv.Error) as error:
            sys.exit(f"{model}: {error}")
        print(f"{model}: {result}")
