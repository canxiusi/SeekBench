"""Conservative, content-addressed task surface for historical regrading."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tomllib


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str, allow_nan=False).encode()).hexdigest()


def inventory(root: Path) -> dict:
    """Hash files and preserve empty directories, permissions and link targets.

    Never follow links. Reject links escaping the tree and special files so a
    recorded input cannot silently depend on unrecorded host state.
    """
    result = {}

    def visit(path: Path) -> None:
        rel = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        entry = {"mode": stat.S_IMODE(mode)}
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            if os.path.isabs(target) or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"external symlink: {rel}")
            entry.update(type="symlink", target=target)
        elif stat.S_ISDIR(mode):
            entry["type"] = "directory"
        elif stat.S_ISREG(mode):
            entry.update(type="file", sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        else:
            raise ValueError(f"unsupported file type: {rel}")
        result[rel] = entry
        if entry["type"] == "directory":
            for child in sorted(path.iterdir()):
                visit(child)

    if root.is_symlink() or not root.is_dir():
        raise ValueError("inventory requires a real directory")
    for path in sorted(root.iterdir()):
        visit(path)
    return result


def surface(task: Path) -> dict:
    cfg = tomllib.loads((task / "task.toml").read_text())
    if cfg.get("steps"):
        raise ValueError("multi-step provenance is not supported yet")
    if cfg.get("verifier", {}).get("environment_mode") != "separate":
        raise ValueError("regrade requires a separate verifier")
    if not (task / "instruction.md").is_file() or not (task / "environment").is_dir():
        raise ValueError("task instruction/environment is missing")
    # Include every unknown TOML section: new agent-affecting schema fields must
    # not accidentally bypass this guard. Only descriptive fields and verifier
    # config are excluded; backend and validate_env remain guarded here.
    visible_config = {k: v for k, v in cfg.items() if k not in ("verifier", "metadata", "task")}
    visible_config["task_name"] = cfg.get("task", {}).get("name", task.name)
    files = inventory(task)
    visible = {k: v for k, v in files.items()
               if k == "instruction.md" or k == "environment" or k.startswith("environment/")}
    for path, entry in visible.items():
        if entry["type"] == "symlink":
            target = (task / path).resolve()
            if path == "instruction.md" or not target.is_relative_to((task / "environment").resolve()):
                raise ValueError("agent-visible symlink depends on files outside environment")
    verifier = {k: v for k, v in files.items() if k == "tests" or k.startswith("tests/")}
    return {"task_name": visible_config["task_name"], "files": visible,
            "config_sha256": digest(visible_config),
            "verifier_sha256": digest({"files": verifier, "config": cfg.get("verifier")})}


def differences(before: dict, after: dict) -> list[str]:
    changed = [k for k in sorted(before["files"].keys() | after["files"].keys())
               if before["files"].get(k) != after["files"].get(k)]
    if before["config_sha256"] != after["config_sha256"]:
        changed.append("task.toml (agent-affecting configuration)")
    if before["task_name"] != after["task_name"]:
        changed.append("task name")
    return changed
