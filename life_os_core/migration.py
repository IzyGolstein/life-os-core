"""Dry-run migration routing for the clean Life OS Markdown map."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path

from .markdown_store import MarkdownRecord, is_active_legacy_path, scan_markdown


@dataclass(frozen=True)
class MigrationItem:
    record_key: str
    old_path: str
    new_path: str | None
    disposition: str
    reason: str
    confidence: str
    record_id: str | None
    record_type: str | None
    status: str | None
    privacy: str | None
    project: str | None
    role: str | None
    updated: str | None
    title: str | None
    wiki_role: str
    source_ids: list[str]
    derived_from: list[str]


def build_manifest(root: Path) -> dict[str, object]:
    records = scan_markdown(root)
    items = [route_record(record) for record in records]
    summary: dict[str, int] = {}
    for item in items:
        summary[item.disposition] = summary.get(item.disposition, 0) + 1
    return {
        "schema_version": "life-os-migration-manifest/v1",
        "source_root": str(root),
        "target_map": [
            "00_me",
            "01_inbox",
            "02_knowledge",
            "03_projects",
            "04_skills",
            "05_system",
            "99_archive",
        ],
        "summary": summary,
        "items": [asdict(item) for item in items],
    }


def route_record(record: MarkdownRecord) -> MigrationItem:
    path = record.path
    if path.startswith("generated/"):
        return item(record, None, "generated_rebuild", "generated index/cache; rebuild in new system", "high")
    if path.startswith("prototypes/life-os-ui-playground/"):
        return item(record, "99_archive/old-ui/" + path, "archive", "old UI playground is not product foundation", "high")
    if path.startswith("local-infra/plane/"):
        return item(record, None, "omit_or_external_repo", "Plane source/runtime should live in life-os-plane, not brain", "high")
    if path.startswith(".pnpm-store/"):
        return item(record, None, "omit", "package cache", "high")
    if path.startswith("agent-system/vendor/"):
        return item(record, "04_skills/vendors/" + path, "vendor", "pinned vendor reference for SkillLens/SkillOpt", "medium")
    if path.startswith(".agents/skills/"):
        return item(record, "04_skills/skills/" + path.removeprefix(".agents/skills/"), "active", "runtime skill", "high")
    if path.startswith(".agents/prompts/"):
        return item(record, "04_skills/prompts/" + path.removeprefix(".agents/prompts/"), "active", "reusable prompt", "high")
    if path.startswith("agent-system/evals/"):
        return item(record, "04_skills/evals/" + path.removeprefix("agent-system/evals/"), "active", "evals belong to skill lab", "high")
    if path.startswith("agent-system/feedback/"):
        return item(record, "04_skills/feedback/" + path.removeprefix("agent-system/feedback/"), "active", "feedback belongs to skill lab", "high")
    if path.startswith("agent-system/optimization/"):
        return item(record, "04_skills/evals/optimization/" + path.removeprefix("agent-system/optimization/"), "active", "SkillOpt run/protocol", "medium")
    if path.startswith("agent-system/schemas/"):
        return item(record, "05_system/schemas/" + path.removeprefix("agent-system/schemas/"), "active", "system schema", "high")
    if path.startswith("agent-system/integrations/"):
        return item(record, "05_system/integrations/" + path.removeprefix("agent-system/integrations/"), "active", "integration config/docs", "high")
    if path.startswith("agent-system/"):
        return item(record, "05_system/" + path.removeprefix("agent-system/"), "active", "portable agent-system contract", "medium")
    if path == "profile.md":
        return item(record, "00_me/profile.md", "active", "core personal profile", "high")
    if path.startswith("notes/user/"):
        return item(record, "00_me/" + path.removeprefix("notes/user/"), "active", "personal context", "high")
    if path.startswith("notes/evals/"):
        return item(record, "04_skills/evals/" + path.removeprefix("notes/evals/"), "active", "eval material", "medium")
    if path.startswith("notes/"):
        return route_note(record)
    if path.startswith("inbox/") or path == "inbox.md":
        return item(record, "01_inbox/" + _basename_or_index(path), "active", "capture/inbox source", "medium")
    if path.startswith("answers/cases/"):
        return item(record, "02_knowledge/answers/cases/" + path.removeprefix("answers/cases/"), "active", "answer case with provenance", "medium")
    if path.startswith("answers/appendices/"):
        return item(record, "02_knowledge/answers/appendices/" + path.removeprefix("answers/appendices/"), "active", "answer appendix", "medium")
    if path.startswith("answers/") or path == "answers/question-ledger.md":
        return item(record, "02_knowledge/answers/" + path.removeprefix("answers/"), "active", "answer index or recurrent question ledger", "medium")
    if path.startswith("projects/"):
        return route_project(record)
    if path.startswith("archive/"):
        return item(record, "99_archive/life-os-1/" + path, "archive", "legacy archive", "high")
    if path in {"AGENTS.md", "README.md", "tasks.md"}:
        return item(record, "05_system/playbooks/" + path, "active", "root operating instructions", "medium")
    if is_active_legacy_path(path):
        return item(record, "99_archive/life-os-1/" + path, "needs_review", "active legacy path needs manual routing", "low")
    return item(record, "99_archive/life-os-1/" + path, "archive", "not part of active core by default", "medium")


def route_note(record: MarkdownRecord) -> MigrationItem:
    path = record.path
    name = path.removeprefix("notes/")
    if "answer" in name or "research" in name:
        return item(record, "02_knowledge/notes/" + name, "active", "knowledge note", "medium")
    if "playbook" in name or "contract" in name or "protocol" in name:
        return item(record, "05_system/playbooks/" + name, "active", "system/playbook note", "medium")
    return item(record, "02_knowledge/notes/" + name, "active", "general durable note", "medium")


def route_project(record: MarkdownRecord) -> MigrationItem:
    path = record.path
    parts = path.split("/")
    if len(parts) == 2 and path.endswith(".md"):
        slug = Path(parts[1]).stem
        return item(record, f"03_projects/{slug}/project.md", "active", "project hub", "high")
    slug = parts[1] if len(parts) > 1 else record.project or "unknown"
    tail = "/".join(parts[2:])
    if "/tickets/" in path or tail.startswith("tickets/") or tail == "tasks.md":
        return item(record, f"03_projects/{slug}/tasks/{Path(path).name}", "active", "project task/ticket", "high")
    if "/runs/" in path or tail.startswith("runs/"):
        return item(record, f"03_projects/{slug}/runs/{Path(path).name}", "active", "project run log", "high")
    if "/artifacts/" in path or tail.startswith("artifacts/"):
        return item(record, f"03_projects/{slug}/artifacts/{Path(path).name}", "active", "project artifact", "medium")
    return item(record, f"03_projects/{slug}/notes/{tail or Path(path).name}", "active", "project note/context", "medium")


def item(
    record: MarkdownRecord,
    new_path: str | None,
    disposition: str,
    reason: str,
    confidence: str,
) -> MigrationItem:
    return MigrationItem(
        record_key=record_key(record),
        old_path=record.path,
        new_path=_normalize_path(new_path) if new_path else None,
        disposition=disposition,
        reason=reason,
        confidence=confidence,
        record_id=record.id,
        record_type=record.type,
        status=record.status,
        privacy=record.privacy,
        project=record.project,
        role=record.role,
        updated=record.updated,
        title=record.title,
        wiki_role=wiki_role(record),
        source_ids=_frontmatter_list(record.frontmatter.get("source_ids")),
        derived_from=_frontmatter_list(record.frontmatter.get("derived_from")),
    )


def _basename_or_index(path: str) -> str:
    if path == "inbox.md":
        return "index.md"
    return path.removeprefix("inbox/")


def _normalize_path(path: str) -> str:
    return re.sub(r"/+", "/", path).strip("/")


def record_key(record: MarkdownRecord) -> str:
    base = record.id or record.path
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", base).strip("-")[:160] or "record"


def wiki_role(record: MarkdownRecord) -> str:
    role = (record.role or "").lower()
    record_type = (record.type or "").lower()
    path = record.path
    if role in {"source_text", "source", "transcript", "raw"}:
        return "source"
    if record_type in {"source", "context"}:
        return "source"
    if path.startswith("inbox/") or "/source" in path or "/transcript" in path:
        return "source"
    return "compiled"


def _frontmatter_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []
