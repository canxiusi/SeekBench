#!/usr/bin/env python3
"""Capture, seal, guard and report local Harbor regrades. No model calls.

Concept follows TBS verify-trials at 48c413db; independently implemented for
functional rewards, immutable tar bundles and explicit source-trial mapping.
Only trusted, single-task, single-step local jobs are supported.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile
import tempfile
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from task_surface import differences, inventory, surface
from cilib import trial_info


# Bound untrusted bundle expansion before creating an extraction destination.
MAX_ARCHIVE_MEMBERS = 100_000
MAX_ARCHIVE_BYTES = 16 * 1024**3
MAX_MEMBER_BYTES = 4 * 1024**3
MAX_PROVENANCE_BYTES = 16 * 1024**2


def read(path: Path) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    value = json.loads(path.read_text(), object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


def capture(task: Path, output: Path, revision: str, expected: int) -> None:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|local:[0-9a-f]{64})", revision):
        raise ValueError("source revision must be a Git SHA or local:<snapshot SHA256>")
    if type(expected) is not int or expected < 1:
        raise ValueError("expected trial count must be positive")
    write(output, {"schema": 1, "source_revision": revision,
                   "expected_trials": expected, "surface": surface(task)})


def trials(job: Path) -> dict:
    if not (job / "config.json").is_file():
        raise ValueError("source must be a local Harbor job, not a Hub ID")
    rows = {}
    candidates = sorted(p for p in job.iterdir() if p.is_dir() and not p.name.startswith("."))
    for trial in candidates:
        if not (trial / "config.json").is_file() and not (trial / "result.json").is_file():
            continue
        config, result = read(trial / "config.json"), read(trial / "result.json")
        trial_id = str(UUID(result["id"]))
        if trial_id in rows:
            raise ValueError("duplicate trial ID")
        rows[trial_id] = {"directory": trial.name, "config": config, "result": result}
    if not rows:
        raise ValueError("no completed source trials")
    return rows


def seal(job: Path, provenance: Path, task: Path, output: Path) -> None:
    record = read(provenance)
    if "inventory" in record or record.get("schema") != 1:
        raise ValueError("expected an unsealed pre-sampling provenance record")
    if record["surface"] != surface(task):
        raise ValueError("task changed during sampling")
    rows = trials(job)
    if len(rows) != record["expected_trials"]:
        raise ValueError("incomplete source job")
    # Config carries the effective task path, even if the job's display name
    # differs. Reject mixed jobs; the archived fingerprint describes one task.
    for row in rows.values():
        if Path(row["config"]["task"]["path"]).resolve() != task.resolve():
            raise ValueError("source trial task does not match captured task")
        if not (job / row["directory"] / "artifacts" / "manifest.json").is_file():
            raise ValueError("source artifacts were not recorded")
    record["trial_ids"] = sorted(rows)
    record["inventory"] = inventory(job)
    write(output, record)


def validate_sealed(record: dict) -> None:
    """Require a complete sealed record; an inventory alone is not provenance."""
    if (type(record.get("schema")) is not int or record["schema"] != 1 or
            not isinstance(record.get("source_revision"), str) or
            not re.fullmatch(r"(?:[0-9a-f]{40}|local:[0-9a-f]{64})", record["source_revision"]) or
            type(record.get("expected_trials")) is not int or record["expected_trials"] < 1 or
            not isinstance(record.get("inventory"), dict) or not record["inventory"]):
        raise ValueError("missing historical provenance; invalid sealed record")
    ids = record.get("trial_ids")
    if (not isinstance(ids, list) or any(not isinstance(tid, str) for tid in ids) or
            len(ids) != record["expected_trials"] or len(set(ids)) != len(ids)):
        raise ValueError("invalid sealed trial set")
    if any(str(UUID(tid)) != tid for tid in ids):
        raise ValueError("noncanonical sealed trial ID")
    captured = record.get("surface")
    if (not isinstance(captured, dict) or not isinstance(captured.get("files"), dict) or
            not isinstance(captured.get("task_name"), str) or not captured["task_name"] or
            any(not isinstance(captured.get(key), str) or
                not re.fullmatch(r"[0-9a-f]{64}", captured[key])
                for key in ("config_sha256", "verifier_sha256"))):
        raise ValueError("invalid sealed task surface")


def check_trial_set(job: Path, record: dict) -> dict:
    rows = trials(job)
    if sorted(rows) != sorted(record["trial_ids"]) or len(rows) != record["expected_trials"]:
        raise ValueError("source trial set is incomplete or changed")
    return rows


def guard(job: Path, provenance: Path, task: Path) -> dict:
    record = read(provenance)
    validate_sealed(record)
    if inventory(job) != record["inventory"]:
        raise ValueError("source job bytes, modes or directories differ from sealed evidence")
    rows = check_trial_set(job, record)
    current = surface(task)
    changed = differences(record["surface"], current)
    if changed:
        raise ValueError("agent-visible task changed: " + ", ".join(changed))
    return {"status": "PASS", "source_revision": record["source_revision"],
            "trials": len(rows), "verifier_changed": current["verifier_sha256"] != record["surface"]["verifier_sha256"]}


def score(result: dict) -> dict:
    error = result.get("exception_info")
    reward = (result.get("verifier_result") or {}).get("rewards") or {}
    value = reward.get("functional")
    if error or type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        return {"functional": None, "status": "INFRA_OR_UNMEASURED"}
    return {"functional": value, "status": "SCORED"}


def score_trial(job: Path, row: dict) -> dict:
    """Use the same raw-reward/result contract as validation and ordinary trials."""
    actual = trial_info(job / row["directory"])
    if actual.get("integrity_errors"):
        return {"functional": None, "status": "INVALID_REWARD",
                "integrity_errors": actual["integrity_errors"]}
    if actual.get("infra") or actual.get("exception"):
        return {"functional": None, "status": "INFRA_OR_UNMEASURED"}
    return {"functional": actual["functional"], "status": "SCORED"}


def report(source: Path, after: Path, harbor_rc: int) -> dict:
    old = trials(source)
    mapped, errors = {}, []
    if (after / "config.json").exists():
        try:
            for row in trials(after).values():
                identity = row["config"].get("source_trial")
                if not isinstance(identity, dict) or not isinstance(identity.get("trial_id"), str):
                    raise ValueError("invalid source_trial.trial_id")
                source_id = str(UUID(identity["trial_id"]))
                if source_id not in old or source_id in mapped:
                    raise ValueError("unknown or duplicate source_trial.trial_id")
                mapped[source_id] = row
        except (ValueError, KeyError, OSError, TypeError) as exc:
            errors.append(str(exc))
    rows = []
    for trial_id, row in old.items():
        new = score_trial(after, mapped[trial_id]) if trial_id in mapped else {
            "functional": None, "status": "NOT_REGRADED"}
        before = score_trial(source, row)
        if before["status"] == "INVALID_REWARD":
            errors.append(f"{trial_id}: invalid source reward")
        rows.append({"source_trial_id": trial_id, "before": before, "after": new,
                     "delta": new["functional"] - before["functional"]
                     if new["functional"] is not None and before["functional"] is not None else None})
        if new["status"] != "SCORED":
            errors.append(f"{trial_id}: {new['status']}")
    if harbor_rc:
        errors.append(f"harbor exit code {harbor_rc}")
    return {"status": "COMPLETE" if not errors else "INCOMPLETE", "errors": errors, "trials": rows}


def pack(job: Path, provenance: Path, output: Path) -> None:
    if job.is_symlink() or not job.is_dir():
        raise ValueError("source job must be a real directory")
    if provenance.is_symlink() or not provenance.is_file():
        raise ValueError("provenance must be a regular file, not a symlink")
    if output.resolve().is_relative_to(job.resolve()):
        raise ValueError("bundle output must be outside the source job")
    record = read(provenance)
    validate_sealed(record)
    check_trial_set(job, record)
    if record.get("inventory") != inventory(job):
        raise ValueError("source differs from sealed evidence")
    # Add each entry once; clear inode deduplication so there are no tar hardlinks.
    with tarfile.open(output, "x:gz") as archive:
        archive.add(provenance, arcname="provenance.json", recursive=False)
        archive.add(job, arcname="job", recursive=False)
        for rel in record["inventory"]:
            archive.inodes.clear()
            archive.add(job / rel, arcname="job/" + rel, recursive=False)


def unpack(archive_path: Path, output: Path) -> None:
    if output.exists() or output.is_symlink():
        raise ValueError("unpack destination already exists")
    with tarfile.open(archive_path) as archive:
        members, names, links = [], set(), set()
        total = 0
        # Iterate instead of getmembers(): stop at the budget before retaining
        # arbitrarily many headers or extracting a compressed expansion bomb.
        for member in archive:
            if len(members) >= MAX_ARCHIVE_MEMBERS:
                raise ValueError("archive member budget exceeded")
            path = PurePosixPath(member.name)
            limit = MAX_PROVENANCE_BYTES if str(path) == "provenance.json" else MAX_MEMBER_BYTES
            if member.size < 0 or member.size > limit:
                raise ValueError("archive member size budget exceeded")
            total += member.size
            if total > MAX_ARCHIVE_BYTES:
                raise ValueError("archive total size budget exceeded")
            if (path.is_absolute() or ".." in path.parts or not path.parts or
                    path.parts[0] not in ("job", "provenance.json") or
                    (path.parts[0] == "provenance.json" and str(path) != "provenance.json")):
                raise ValueError("unsafe archive path")
            if str(path) in names or not (member.isfile() or member.isdir() or member.issym()):
                raise ValueError("duplicate or unsupported archive member")
            if ((str(path) == "job" and not member.isdir()) or
                    (str(path) == "provenance.json" and not member.isfile())):
                raise ValueError("invalid archive root entry type")
            if member.mode & 0o7000:
                raise ValueError("special permission bits in archive")
            names.add(str(path))
            members.append(member)
            if member.issym():
                links.add(path)
                target = Path("/bundle") / str(path.parent) / member.linkname
                if Path(member.linkname).is_absolute() or not target.resolve().is_relative_to(Path("/bundle/job")):
                    raise ValueError("escaping archive symlink")
        if not {"job", "provenance.json"}.issubset(names):
            raise ValueError("archive must contain job and provenance.json roots")
        for member in members:
            if any(parent in links for parent in PurePosixPath(member.name).parents):
                raise ValueError("archive writes through symlink")
        # Avoid archived ownership; never expose a partially validated bundle
        # at output, including when hashes or sealed trial IDs fail validation.
        def checked(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
            member = copy.copy(member)
            member.uid = member.gid = member.uname = member.gname = None
            return member
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".regrade-unpack-", dir=output.parent) as temporary:
            staged = Path(temporary) / "bundle"
            staged.mkdir()
            archive.extractall(staged, members=members, filter=checked)
            record = read(staged / "provenance.json")
            validate_sealed(record)
            if record["inventory"] != inventory(staged / "job"):
                raise ValueError("unpacked source differs from sealed evidence")
            check_trial_set(staged / "job", record)
            if output.exists() or output.is_symlink():
                raise ValueError("unpack destination already exists")
            staged.rename(output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("capture")
    p.add_argument("task", type=Path); p.add_argument("output", type=Path)
    p.add_argument("--revision", required=True); p.add_argument("--expected-trials", type=int, required=True)
    for name in ("seal", "guard"):
        p = commands.add_parser(name)
        for arg in ("job", "provenance", "task", "output"):
            p.add_argument(arg, type=Path)
    p = commands.add_parser("report")
    for arg in ("source", "after", "output"):
        p.add_argument(arg, type=Path)
    p.add_argument("--harbor-rc", type=int, required=True)
    p = commands.add_parser("pack")
    for arg in ("job", "provenance", "output"):
        p.add_argument(arg, type=Path)
    p = commands.add_parser("unpack")
    p.add_argument("archive", type=Path); p.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "capture":
            capture(args.task, args.output, args.revision, args.expected_trials)
        elif args.command == "seal":
            seal(args.job, args.provenance, args.task, args.output)
        elif args.command == "guard":
            write(args.output, guard(args.job, args.provenance, args.task))
        elif args.command == "report":
            result = report(args.source, args.after, args.harbor_rc)
            write(args.output, result)
            lines = ["| Source trial | Before | After | Delta | Status |", "|---|---|---|---|---|"]
            for row in result["trials"]:
                lines.append(f"| {row['source_trial_id']} | {row['before']['functional']} | {row['after']['functional']} | {row['delta']} | {row['after']['status']} |")
            args.output.with_suffix(".md").write_text(result["status"] + "\n\n" + "\n".join(lines) + "\n")
            return int(result["status"] != "COMPLETE")
        elif args.command == "pack":
            pack(args.job, args.provenance, args.output)
        elif args.command == "unpack":
            unpack(args.archive, args.output)
    except (ValueError, KeyError, OSError, TypeError, tarfile.TarError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
