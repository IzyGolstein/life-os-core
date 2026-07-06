"""Constrained Git actions for Life OS UI."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


ALLOWED_REPOS = {
    "life-os": Path("."),
    "plane": Path("local-infra/plane/source/plane"),
}


def git_status_payload(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    repo_id, repo = resolve_git_repo(root, payload)
    try:
        diff_stat = run_git(repo, ["diff", "--stat", "HEAD"], timeout=20)
    except ValueError:
        diff_stat = run_git(repo, ["diff", "--stat"], timeout=20) + run_git(repo, ["diff", "--cached", "--stat"], timeout=20)
    return {
        "ok": True,
        "repo_id": repo_id,
        "repo_path": str(repo),
        "branch": run_git(repo, ["branch", "--show-current"], timeout=10).strip(),
        "status": run_git(repo, ["status", "--short"], timeout=10),
        "diff_stat": diff_stat,
    }


def git_commit_payload(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    repo_id, repo = resolve_git_repo(root, payload)
    message = " ".join(str(payload.get("message") or "").split())
    if len(message) < 8:
        raise ValueError("commit message must be at least 8 characters")
    if not bool(payload.get("confirm")):
        raise ValueError("confirm=true is required before committing from UI")
    before = git_status_payload(root, {"repo_id": repo_id})
    if not str(before.get("status") or "").strip():
        raise ValueError("no changes to commit")
    run_git(repo, ["add", "-A"], timeout=30)
    commit_output = run_git(repo, ["commit", "-m", message], timeout=90)
    commit_hash = run_git(repo, ["rev-parse", "--short", "HEAD"], timeout=10).strip()
    after = git_status_payload(root, {"repo_id": repo_id})
    return {
        "ok": True,
        "repo_id": repo_id,
        "repo_path": str(repo),
        "commit": commit_hash,
        "output": commit_output,
        "before": before,
        "after": after,
    }


def resolve_git_repo(root: Path, payload: dict[str, Any]) -> tuple[str, Path]:
    repo_id = str(payload.get("repo_id") or payload.get("repo") or "life-os").strip()
    if repo_id not in ALLOWED_REPOS:
        raise ValueError(f"unsupported repo_id: {repo_id}")
    repo = (root / ALLOWED_REPOS[repo_id]).resolve()
    root_resolved = root.resolve()
    if repo != root_resolved and root_resolved not in repo.parents:
        raise ValueError("repo path escapes Life OS root")
    if not (repo / ".git").exists():
        raise ValueError(f"allowed repo is not a git repository: {repo_id}")
    return repo_id, repo


def run_git(repo: Path, args: list[str], *, timeout: int) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "git command failed").strip()
        raise ValueError(detail)
    return completed.stdout
