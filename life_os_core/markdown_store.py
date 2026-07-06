"""Markdown scanning and frontmatter parsing for Life OS Core."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT_FILES = {"AGENTS.md", "README.md", "profile.md", "inbox.md", "tasks.md"}
ACTIVE_DIRS = {"projects", "answers", "notes", "inbox"}
IGNORED_DIRS = {".git", ".pnpm-store", "__pycache__", "node_modules"}


@dataclass(frozen=True)
class MarkdownRecord:
    path: str
    id: str | None
    type: str | None
    status: str | None
    privacy: str | None
    project: str | None
    role: str | None
    updated: str | None
    title: str | None
    frontmatter: dict[str, Any]


def parse_frontmatter(text: str) -> dict[str, Any] | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end == -1:
        return None
    raw = text[4:end]
    meta: dict[str, Any] = {}
    current_key: str | None = None
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key_match = re.match(r"^([A-Za-z0-9_.-]+):(?:\s*(.*))?$", line)
        if key_match:
            current_key = key_match.group(1)
            value = (key_match.group(2) or "").strip()
            meta[current_key] = [] if value == "" else value.strip("'\"")
            continue
        list_match = re.match(r"^\s*-\s+(.+?)\s*$", line)
        if list_match and current_key:
            existing = meta.setdefault(current_key, [])
            if isinstance(existing, list):
                existing.append(list_match.group(1).strip().strip("'\""))
    return meta


def first_heading(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return None


def should_scan(path: Path, root: Path) -> bool:
    rel = path.relative_to(root)
    return not any(part in IGNORED_DIRS for part in rel.parts)


def is_active_legacy_path(rel_path: str) -> bool:
    parts = rel_path.split("/")
    if not parts or parts[0] == "archive":
        return False
    if len(parts) == 1:
        return parts[0] in ROOT_FILES
    return parts[0] in ACTIVE_DIRS


def read_record(root: Path, path: Path) -> MarkdownRecord:
    text = path.read_text(encoding="utf-8")
    meta = parse_frontmatter(text) or {}
    rel = path.relative_to(root).as_posix()
    return MarkdownRecord(
        path=rel,
        id=_str(meta.get("id")),
        type=_str(meta.get("type")),
        status=_str(meta.get("status")),
        privacy=_str(meta.get("privacy")),
        project=_str(meta.get("project")),
        role=_str(meta.get("role")),
        updated=_str(meta.get("updated")),
        title=_str(meta.get("title")) or first_heading(text),
        frontmatter=meta,
    )


def scan_markdown(root: Path) -> list[MarkdownRecord]:
    records: list[MarkdownRecord] = []
    for path in sorted(root.rglob("*.md")):
        if should_scan(path, root):
            records.append(read_record(root, path))
    return records


def _str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None

