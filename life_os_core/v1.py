"""V1 Life OS dashboard helpers.

This module keeps the root UI file-backed and small: Markdown remains the
source of truth, while these helpers provide stable JSON shapes for the browser.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .markdown_store import parse_frontmatter, first_heading
from .migration import build_manifest
from .providers import list_provider_previews
from .tenant_store import load_tenant_state, public_attachment_payload


MAX_RECORD_MARKDOWN_CHARS = 120_000
MAX_REVIEW_NOTE_CHARS = 20_000
DEFAULT_TENANT_ID = "local-default"

GOLDEN_TASKS = [
    {
        "id": "english-ielts",
        "label": "English / IELTS",
        "query": "Plan the English IELTS module using my existing Life OS context and recent IELTS cheatsheet.",
        "profile": "learning",
        "proof": "Context includes learning records; result can become a module task or review note.",
    },
    {
        "id": "side-project-coding",
        "label": "Side-project coding",
        "query": "Prepare a Codex task for a Polymarket data-science side project with context, validation, and writeback.",
        "profile": "execution",
        "proof": "Context includes project/task/backend records and produces a bounded Codex packet.",
    },
    {
        "id": "research-data-work",
        "label": "Research / data",
        "query": "Prepare a research/data workflow for literature, econometrics, and reproducible analysis.",
        "profile": "research",
        "proof": "Context includes answer/source records and keeps source claims traceable.",
    },
]


def dashboard_payload(root: Path, *, record_limit: int = 240, run_limit: int = 80) -> dict[str, Any]:
    manifest = build_manifest(root)
    raw_items = [item for item in manifest.get("items", []) if isinstance(item, dict)]
    active_records = [
        normalize_record_item(item)
        for item in raw_items
        if str(item.get("disposition") or "") in {"active", "needs_review"}
    ]
    active_records = sorted(active_records, key=record_sort_key)
    tasks = [item for item in active_records if is_task_record(item) and str(item.get("status") or "") != "archived"]
    runs = run_records(root, limit=run_limit)
    providers = list_provider_previews(root)
    return {
        "ok": True,
        "schema_version": "life-os-v1-dashboard/v1",
        "summary": {
            "records": len(active_records),
            "tasks": len(tasks),
            "runs": len(runs),
            "source_records": sum(1 for item in active_records if item.get("wiki_role") == "source"),
            "compiled_records": sum(1 for item in active_records if item.get("wiki_role") == "compiled"),
        },
        "records": active_records[:record_limit],
        "tasks": tasks[:120],
        "runs": runs,
        "providers": providers,
        "golden_tasks": GOLDEN_TASKS,
        "migration_summary": manifest.get("summary") or {},
    }


def record_detail_payload(root: Path, key: str) -> dict[str, Any]:
    item = find_record_item(root, key)
    path = safe_repo_markdown_path(root, str(item.get("old_path") or ""))
    markdown = path.read_text(encoding="utf-8", errors="replace")
    truncated = len(markdown) > MAX_RECORD_MARKDOWN_CHARS
    if truncated:
        markdown = markdown[:MAX_RECORD_MARKDOWN_CHARS].rstrip() + "\n\n...[truncated]"
    return {
        "ok": True,
        "record": normalize_record_item(item),
        "markdown": markdown,
        "truncated": truncated,
    }


def run_records(root: Path, *, limit: int = 80) -> list[dict[str, Any]]:
    run_root = root / "projects"
    if not run_root.exists():
        return []
    paths = [
        path
        for path in run_root.glob("*/runs/*")
        if path.is_file() and path.suffix.lower() in {".md", ".json", ".txt", ".patch"}
    ]
    paths = sorted(paths, key=lambda item: item.stat().st_mtime, reverse=True)
    return [run_record_payload(root, path) for path in paths[:limit]]


def run_record_payload(root: Path, path: Path) -> dict[str, Any]:
    rel = path.relative_to(root).as_posix()
    text = ""
    meta: dict[str, Any] = {}
    title = path.name
    if path.suffix.lower() in {".md", ".txt", ".patch"}:
        text = path.read_text(encoding="utf-8", errors="replace")[:40_000]
        meta = parse_frontmatter(text) or {}
        title = str(meta.get("title") or first_heading(text) or path.stem)
    elif path.suffix.lower() == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            title = str(data.get("label") or data.get("id") or path.stem)
            meta = {key: data.get(key) for key in ("id", "status", "provider", "execution_provider") if data.get(key)}
    return {
        "record_key": safe_key(str(meta.get("id") or rel)),
        "path": rel,
        "title": title,
        "role": str(meta.get("role") or run_role_from_path(path)),
        "status": str(meta.get("status") or ""),
        "provider": str(meta.get("execution_provider") or meta.get("provider") or ""),
        "updated": str(meta.get("updated") or ""),
        "mtime": path.stat().st_mtime,
        "size": path.stat().st_size,
        "kind": path.suffix.lower().lstrip(".") or "file",
        "wiki_role": "compiled",
    }


def attachments_payload(root: Path, *, tenant_id: str = DEFAULT_TENANT_ID, project_id: str = "") -> dict[str, Any]:
    try:
        state = load_tenant_state(root, tenant_id)
    except ValueError:
        return {"ok": True, "tenant_id": tenant_id, "project_id": project_id, "attachments": []}
    attachments = []
    for attachment in state.get("attachments", {}).values():
        if not isinstance(attachment, dict) or attachment.get("is_deleted"):
            continue
        if project_id and attachment.get("project_id") != project_id:
            continue
        attachments.append(public_attachment_payload(attachment))
    attachments = sorted(attachments, key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
    return {"ok": True, "tenant_id": tenant_id, "project_id": project_id, "attachments": attachments}


def save_review_payload(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    note = clean_review_text(payload.get("note"))
    if not note:
        raise ValueError("review note is required")
    outcome = clean_review_outcome(payload.get("outcome"))
    source_path = safe_optional_relative_path(payload.get("source_path"))
    run_id = safe_optional_identifier(payload.get("run_id"))
    title = clean_title(payload.get("title") or "Life OS V1 review")
    run_dir = root / "projects/life-os/runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    review_id = f"life_os_review_{utc_stamp(compact=True)}"
    path = unique_path(run_dir / f"{today()}-{slugify(title, 'review')}-review.md")
    path.write_text(render_review_markdown(review_id, title, outcome, note, source_path, run_id), encoding="utf-8")
    return {
        "ok": True,
        "schema_version": "life-os-review/v1",
        "id": review_id,
        "review_path": path.relative_to(root).as_posix(),
        "outcome": outcome,
        "source_path": source_path,
        "run_id": run_id,
    }


def find_record_item(root: Path, key: str) -> dict[str, Any]:
    wanted = key.strip()
    if not wanted:
        raise ValueError("record key is required")
    decoded = wanted
    manifest = build_manifest(root)
    candidates = [item for item in manifest.get("items", []) if isinstance(item, dict)]
    for item in candidates:
        aliases = {
            str(item.get("record_key") or ""),
            str(item.get("record_id") or ""),
            str(item.get("old_path") or ""),
            str(item.get("new_path") or ""),
            safe_key(str(item.get("old_path") or "")),
            safe_key(str(item.get("record_id") or "")),
        }
        if decoded in aliases:
            return item
    raise ValueError(f"Unknown record: {key}")


def normalize_record_item(item: dict[str, Any]) -> dict[str, Any]:
    old_path = str(item.get("old_path") or "")
    new_path = str(item.get("new_path") or "")
    record_type = str(item.get("record_type") or infer_record_type(old_path, new_path))
    return {
        "record_key": str(item.get("record_key") or safe_key(old_path)),
        "id": str(item.get("record_id") or item.get("record_key") or safe_key(old_path)),
        "old_path": old_path,
        "new_path": new_path,
        "path": old_path,
        "target_path": new_path,
        "title": str(item.get("title") or Path(old_path).stem or "Untitled"),
        "type": record_type,
        "status": str(item.get("status") or ""),
        "privacy": str(item.get("privacy") or ""),
        "project": str(item.get("project") or project_from_path(old_path)),
        "role": str(item.get("role") or ""),
        "updated": str(item.get("updated") or ""),
        "disposition": str(item.get("disposition") or ""),
        "reason": str(item.get("reason") or ""),
        "confidence": str(item.get("confidence") or ""),
        "wiki_role": str(item.get("wiki_role") or "compiled"),
        "source_ids": list(item.get("source_ids") or []),
        "derived_from": list(item.get("derived_from") or []),
    }


def safe_repo_markdown_path(root: Path, relative_path: str) -> Path:
    rel = Path(relative_path)
    if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
        raise ValueError("invalid record path")
    if rel.suffix.lower() != ".md":
        raise ValueError("record is not a Markdown file")
    path = (root / rel).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("record path escapes repository") from exc
    if not path.exists() or not path.is_file():
        raise ValueError("record file is unavailable")
    return path


def is_task_record(item: dict[str, Any]) -> bool:
    path = str(item.get("old_path") or item.get("path") or "")
    record_type = str(item.get("type") or item.get("record_type") or "")
    role = str(item.get("role") or "")
    return record_type == "task" or role == "codex_ticket" or "/tickets/" in path or path.endswith("/tasks.md")


def record_sort_key(item: dict[str, Any]) -> tuple[int, str]:
    type_rank = {"project": 0, "task": 1, "answer": 2, "note": 3, "context": 4}
    return (type_rank.get(str(item.get("type") or ""), 8), str(item.get("title") or item.get("path") or ""))


def project_from_path(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 2 and parts[0] == "projects":
        return Path(parts[1]).stem
    return ""


def infer_record_type(old_path: str, new_path: str) -> str:
    path = f"{old_path} {new_path}"
    if "/tickets/" in path or path.endswith("tasks.md"):
        return "task"
    if "/runs/" in path:
        return "run"
    if old_path.startswith("projects/") and old_path.count("/") == 1:
        return "project"
    if old_path.startswith("answers/"):
        return "answer"
    if old_path.startswith("inbox/"):
        return "source"
    return "note"


def run_role_from_path(path: Path) -> str:
    name = path.name.lower()
    if "handoff" in name:
        return "run_handoff"
    if "review" in name:
        return "run_review"
    if "transcript" in name or path.suffix == ".txt":
        return "run_log"
    if path.suffix == ".patch":
        return "patch"
    return "run_result"


def render_review_markdown(review_id: str, title: str, outcome: str, note: str, source_path: str, run_id: str) -> str:
    source_line = f"source_record: {source_path}" if source_path else "source_record: ''"
    run_line = f"run_id: {run_id}" if run_id else "run_id: ''"
    return f"""---
id: {review_id}
type: feedback
status: active
privacy: sensitive
updated: {today()}
role: run_review
review_outcome: {outcome}
{source_line}
{run_line}
---

# {title}

## Outcome

{outcome}

## Review Note

{note.strip()}
"""


def clean_review_text(value: object) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_REVIEW_NOTE_CHARS:
        raise ValueError("review note is too long")
    return text


def clean_review_outcome(value: object) -> str:
    outcome = str(value or "note").strip().lower().replace(" ", "_")
    allowed = {"accepted", "needs_changes", "blocked", "note"}
    if outcome not in allowed:
        return "note"
    return outcome


def safe_optional_relative_path(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    rel = Path(text)
    if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
        raise ValueError("invalid source path")
    return rel.as_posix()


def safe_optional_identifier(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return re.sub(r"[^a-zA-Z0-9_.:-]+", "-", text).strip("-")[:180]


def clean_title(value: object) -> str:
    text = re.sub(r"\s+", " ", str(value or "").strip())
    return text[:120] or "Life OS V1 review"


def safe_key(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-")[:160] or "record"


def slugify(value: str, default: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.lower()).strip("-")
    return slug[:80] or default


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    for index in range(2, 1000):
        candidate = path.with_name(f"{stem}-{index}{suffix}")
        if not candidate.exists():
            return candidate
    raise ValueError("could not allocate unique review path")


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def utc_stamp(*, compact: bool = False) -> str:
    now = datetime.now(timezone.utc)
    if compact:
        return now.strftime("%Y%m%d%H%M%S")
    return now.strftime("%Y-%m-%d-%H%M%S")
