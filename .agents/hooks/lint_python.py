#!/usr/bin/env python3
"""Antigravity lifecycle hook running Ruff and ty on modified Python files."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
EXCLUDED_TOP_DIRS = frozenset(
    {
        "BSEC",
        "bme68x-python-library-bsec2.6.1.0",
        "whisper.cpp",
        "dependencies",
        ".venv",
        "venv",
        ".git",
        ".claude",
    }
)
MAX_OUTPUT_CHARS = 6000


def _find_tool(name: str) -> str | None:
    venv_tool = REPO_ROOT / ".venv" / "bin" / name
    if venv_tool.is_file():
        return str(venv_tool)
    return shutil.which(name)


def _normalize_repo_python_file(raw_path: str, base_dir: Path) -> str | None:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    try:
        rel = resolved.relative_to(REPO_ROOT)
    except ValueError:
        return None
    if resolved.suffix != ".py" or not resolved.is_file():
        return None
    if rel.parts and rel.parts[0] in EXCLUDED_TOP_DIRS:
        return None
    return rel.as_posix()


def _git_changed_python_files() -> list[str]:
    result = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return []

    tokens = result.stdout.decode("utf-8", errors="replace").split("\0")
    files: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path_str = entry[3:]
        if status[0] in {"R", "C"} and idx < len(tokens):
            idx += 1  # Skip original path for renames/copies.
        if "D" in status:
            continue
        normalized = _normalize_repo_python_file(path_str, REPO_ROOT)
        if normalized is not None:
            files.append(normalized)
    return sorted(set(files))


def _run_cmd(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    output = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    return proc.returncode, output


def _check_files(rel_paths: list[str]) -> list[str]:
    if not rel_paths:
        return []

    sections: list[str] = []
    ruff = _find_tool("ruff")
    if ruff:
        rc, out = _run_cmd([ruff, "check", "--no-fix", "--output-format=concise", *rel_paths])
        if rc != 0 and out:
            sections.append(f"[ruff check]\n{out}")

        rc, out = _run_cmd([ruff, "format", "--check", "--diff", *rel_paths])
        if rc != 0:
            detail = out or f"Formatting differs in: {', '.join(rel_paths)}"
            sections.append(f"[ruff format --check]\n{detail}")

    ty = _find_tool("ty")
    if ty:
        rc, out = _run_cmd([ty, "check", "--output-format=concise", "--no-progress", *rel_paths])
        if rc != 0 and out:
            sections.append(f"[ty check]\n{out}")

    return sections


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return f"{text[:MAX_OUTPUT_CHARS]}\n... (output truncated)"


def _handle_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("error"):
        return {}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {}

    raw_path = args.get("Path") or args.get("path") or args.get("TargetFile")
    if not isinstance(raw_path, str) or not raw_path:
        return {}

    base_dir = Path(payload["cwd"]) if isinstance(payload.get("cwd"), str) else REPO_ROOT
    rel_path = _normalize_repo_python_file(raw_path, base_dir)
    if rel_path is None:
        return {}

    sections = _check_files([rel_path])
    if not sections:
        return {}

    report = _truncate("\n\n".join(sections))
    return {
        "overwriteResult": (
            f"File {rel_path} was updated, but lint/type checks reported issues:\n\n"
            f"{report}\n\n"
            "Fix these issues (you can run `.venv/bin/ruff format` / `.venv/bin/ruff check --fix`)."
        )
    }


def _handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {"decision": "allow"}
    if payload.get("continuationActive"):
        return {"decision": "allow"}

    changed_files = _git_changed_python_files()
    sections = _check_files(changed_files)
    if not sections:
        return {"decision": "allow"}

    report = _truncate("\n\n".join(sections))
    return {
        "decision": "continue",
        "reason": (
            "Ruff/ty checks failed on modified Python files. "
            "Fix these issues before finishing:\n\n"
            f"{report}"
        ),
    }


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print("{}")
        return 0

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("{}")
        return 0

    if not isinstance(payload, dict):
        print("{}")
        return 0

    event = payload.get("hookEventName", "")
    if event == "PostToolUse":
        response = _handle_post_tool_use(payload)
    elif event == "Stop":
        response = _handle_stop(payload)
    else:
        response = {}

    print(json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
