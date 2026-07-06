"""Context preview logic for Life OS Core."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .migration import build_manifest


@dataclass(frozen=True)
class ContextPreview:
    profile: str
    included: list[dict[str, object]]
    excluded: list[dict[str, str]]
    notes: list[str]


def preview_context(root: Path, query: str, profile: str | None = None, limit: int = 12) -> ContextPreview:
    text = query.lower()
    selected_profile = profile or infer_profile(text)
    manifest = build_manifest(root)
    items = manifest["items"]
    assert isinstance(items, list)

    included: list[dict[str, object]] = []
    excluded = [
        {"path": "99_archive/", "reason": "archive excluded by default"},
        {"path": "00_me/", "reason": "personal memory selected only by context pack"},
        {"path": "prototypes/life-os-ui-playground/", "reason": "old UI playground excluded from new product"},
    ]

    preferred_prefixes = prefixes_for_profile(selected_profile)
    ranked_items = sorted(
        (raw for raw in items if isinstance(raw, dict)),
        key=lambda raw: score_item(raw, selected_profile, text),
        reverse=True,
    )

    for raw in ranked_items:
        if not isinstance(raw, dict):
            continue
        new_path = str(raw.get("new_path") or "")
        disposition = str(raw.get("disposition") or "")
        if disposition not in {"active", "needs_review"}:
            continue
        if any(new_path.startswith(prefix) for prefix in preferred_prefixes):
            score = score_item(raw, selected_profile, text)
            if score <= 0:
                continue
            included.append(
                {
                    "record_key": _str(raw.get("record_key")),
                    "old_path": _str(raw.get("old_path")),
                    "new_path": _str(raw.get("new_path")),
                    "title": _str(raw.get("title")),
                    "record_type": _str(raw.get("record_type")),
                    "role": _str(raw.get("role")),
                    "wiki_role": _str(raw.get("wiki_role")) or "compiled",
                    "source_ids": _list(raw.get("source_ids")),
                    "derived_from": _list(raw.get("derived_from")),
                    "reason": reason_for_profile(selected_profile),
                }
            )
        if len(included) >= limit:
            break

    return ContextPreview(
        profile=selected_profile,
        included=included,
        excluded=excluded,
        notes=[
            "This is a preview only; no prompt is executed.",
            "Personal context is opt-in by profile, not globally injected.",
        ],
    )


def infer_profile(text: str) -> str:
    if any(word in text for word in ("магистр", "master", "admission", "phd", "университет")):
        return "personal_admissions"
    if any(
        word in text
        for word in (
            "код",
            "codex",
            "claude",
            "repo",
            "backend",
            "frontend",
            "plane",
            "provider",
            "agent",
            "агент",
            "skill",
            "скилл",
            "skillopt",
            "skilllens",
            "feedback",
            "фидбек",
        )
    ):
        return "execution"
    if any(word in text for word in ("исслед", "research", "paper", "evidence", "ml", "model")):
        return "research"
    if any(word in text for word in ("ielts", "english", "англий")):
        return "learning"
    return "minimal"


def prefixes_for_profile(profile: str) -> list[str]:
    if profile == "personal_admissions":
        return ["00_me/", "03_projects/masters-applications", "02_knowledge/answers/"]
    if profile == "execution":
        return ["03_projects/life-os/", "05_system/", "04_skills/skills/", "04_skills/prompts/life-os-"]
    if profile == "research":
        return ["02_knowledge/questions/", "02_knowledge/answers/", "02_knowledge/notes/"]
    if profile == "learning":
        return ["00_me/context-packs/english", "02_knowledge/notes/", "03_projects/eng/"]
    return ["03_projects/life-os/project.md", "02_knowledge/notes/"]


def reason_for_profile(profile: str) -> str:
    return {
        "personal_admissions": "admissions/career context profile",
        "execution": "execution/project/provider context profile",
        "research": "research and prior-answer context profile",
        "learning": "learning/English context profile",
    }.get(profile, "minimal context profile")


def score_item(raw: dict[object, object], profile: str, query: str) -> int:
    path = str(raw.get("new_path") or "")
    old_path = str(raw.get("old_path") or "")
    title = str(raw.get("title") or "")
    haystack = f"{path} {old_path} {title}".lower()
    score = 0
    token_score = 0

    for token in useful_tokens(query):
        if token in haystack:
            token_score += 4
    score += token_score

    if profile == "execution":
        score += _prefix_score(
            path,
            [
                ("03_projects/life-os/project.md", 40),
                ("03_projects/life-os/notes/backend-documentation.md", 38),
                ("03_projects/life-os/notes/ui-requirements-index.md", 34),
                ("03_projects/life-os/notes/architecture/", 30),
                ("05_system/schemas/", 26),
                ("05_system/integrations/", 24),
                ("05_system/playbooks/", 18),
                ("04_skills/skills/coding-provider-adapter/", 17),
                ("04_skills/skills/coding-security-sanity/", 16),
                ("04_skills/skills/coding-feature-implementation/", 15),
                ("04_skills/prompts/life-os-plane-markdown-core-integration.md", 14),
            ],
        )
    elif profile == "personal_admissions":
        score += _prefix_score(path, [("00_me/", 30), ("03_projects/masters-applications", 28)])
    elif profile == "research":
        score += _prefix_score(path, [("02_knowledge/answers/", 24), ("02_knowledge/notes/", 18)])
    elif profile == "learning":
        score += _prefix_score(path, [("00_me/context-packs/", 24), ("03_projects/eng/", 18)])
    else:
        score += _prefix_score(path, [("03_projects/life-os/project.md", 12)]) if token_score else 0

    if "99_archive/" in path:
        score -= 100
    if "old-ui" in path or "prototypes/life-os-ui-playground" in old_path:
        score -= 100
    return score


def useful_tokens(query: str) -> list[str]:
    raw = [token.strip(".,:;!?()[]{}\"'`").lower() for token in query.split()]
    return [token for token in raw if len(token) >= 4]


def _prefix_score(path: str, rules: list[tuple[str, int]]) -> int:
    for prefix, value in rules:
        if path.startswith(prefix):
            return value
    return 0


def _str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


def _list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value]
    return []
