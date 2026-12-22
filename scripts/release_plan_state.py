#!/usr/bin/env python3
"""Prove a checkout carries a committed source tree and one frozen release plan."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

PLAN = ".release-plan.json"
EVIDENCE = ".release-inputs.json"
POLICY = ".release-policy.json"


def git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", *arguments], cwd=root, text=True, stderr=subprocess.PIPE
    ).strip()


def declared_inputs(root: Path) -> set[str]:
    """Return the version inputs a frozen release plan is allowed to stamp."""
    policy = json.loads((root / POLICY).read_text())
    return {item["path"] for item in (policy.get("versioning") or {}).get("files", [])}


def uncommitted(root: Path) -> list[str]:
    """Return modified and untracked paths without trusting porcelain layout."""
    return [
        path
        for listing in (
            ("diff", "--name-only", "--relative"),
            ("ls-files", "--others", "--exclude-standard"),
        )
        for path in git(root, *listing).splitlines()
        if path
    ]


def require_only_plan_edits(root: Path, message: str) -> None:
    """Refuse anything a frozen release plan did not write into a clean checkout."""
    dirty = uncommitted(root)
    if not dirty:
        return
    if not (root / PLAN).is_file():
        raise ValueError(message)
    if [path for path in dirty if path not in declared_inputs(root) | {PLAN, EVIDENCE}]:
        raise ValueError(
            "Only the frozen release plan may change a committed checkout before packaging"
        )
