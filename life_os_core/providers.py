"""Provider launch previews for Codex and Claude Code."""

from __future__ import annotations

import json
import os
import shutil
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ProviderPreview:
    provider: str
    installed: bool
    executable: str | None
    launch_mode: str
    command_preview: list[str]
    setup_hint: str | None
    safety: list[str]


def preview_provider(provider: str, root: Path, task_path: str | None = None) -> ProviderPreview:
    normalized = normalize_provider(provider)
    runner = provider_runner_provider_status(normalized)
    if normalized == "codex_cli":
        exe = runner.get("executable") if runner else shutil.which("codex")
        installed = bool(runner.get("installed")) if runner else bool(exe)
        prompt = task_path or "<prompt-or-ticket-path>"
        return ProviderPreview(
            provider=normalized,
            installed=installed,
            executable=str(exe) if exe else None,
            launch_mode="host_provider_runner" if runner else "explicit_approval_then_backend_exec",
            command_preview=["codex", "exec", "--sandbox", "workspace-write", "--", f"Read {prompt} and produce a bounded result."],
            setup_hint=None if installed else "Install or expose Codex CLI on PATH, or start the Life OS host provider runner.",
            safety=common_safety(root),
        )
    if normalized == "claude_code":
        exe = runner.get("executable") if runner else shutil.which("claude")
        installed = bool(runner.get("installed")) if runner else bool(exe)
        prompt = task_path or "<prompt-or-ticket-path>"
        return ProviderPreview(
            provider=normalized,
            installed=installed,
            executable=str(exe) if exe else None,
            launch_mode="host_provider_runner" if runner else "interactive_handoff_first",
            command_preview=["claude", "--print", f"Read {prompt} and propose a bounded plan before edits."],
            setup_hint=None if installed else "Install Claude Code CLI and authenticate it; keep credentials outside Markdown, or start the Life OS host provider runner.",
            safety=common_safety(root),
        )
    raise ValueError(f"Unknown provider: {provider}")


def list_provider_previews(root: Path) -> list[dict[str, object]]:
    return [
        asdict(preview_provider("codex_cli", root)),
        asdict(preview_provider("claude_code", root)),
    ]


def normalize_provider(provider: str) -> str:
    value = provider.strip().lower().replace("-", "_")
    aliases = {
        "codex": "codex_cli",
        "codex_cli": "codex_cli",
        "claude": "claude_code",
        "claude_cli": "claude_code",
        "claude_code": "claude_code",
    }
    if value not in aliases:
        raise ValueError(f"Unknown provider: {provider}")
    return aliases[value]


def provider_runner_provider_status(provider: str) -> dict[str, Any]:
    runner_url = str(os.environ.get("LIFE_OS_PROVIDER_RUNNER_URL") or "").strip().rstrip("/")
    if not runner_url:
        return {}
    try:
        with urllib.request.urlopen(f"{runner_url}/v1/status", timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError):
        return {}
    providers = payload.get("providers") if isinstance(payload, dict) else None
    status = providers.get(provider) if isinstance(providers, dict) else None
    return status if isinstance(status, dict) else {}


def common_safety(root: Path) -> list[str]:
    return [
        f"repo root is fixed: {root}",
        "browser/UI never runs shell directly",
        "provider execution must go through RunRequest",
        "unknown providers are rejected",
        "secrets stay in environment variables, not Markdown",
    ]
