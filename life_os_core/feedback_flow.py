"""FeedbackEvent candidate extraction and gated SkillOpt review contracts."""

from __future__ import annotations

import hashlib
import html
import json
import re
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .pilot_state import load_pilot_state
from .plane_assets import comments_as_history

CANDIDATE_STATE_RELATIVE_PATH = Path("projects/life-os/artifacts/feedback-candidates.json")
LEDGER_PATH = "agent-system/feedback/ledger.md"
SKILLLENS_RUBRIC_PATH = "agent-system/feedback/skilllens-rubric.md"
SKILLOPT_PROTOCOL_PATH = "agent-system/optimization/skillopt-protocol.md"

REVIEW_STATUSES = {"candidate", "accepted", "rejected"}
EVAL_STATUSES = {"none", "candidate", "locked"}
SKILL_TARGETS = {"skill", "prompt"}

FEEDBACK_LABELS: dict[str, dict[str, str]] = {
    "feedback-bad-context": {
        "name": "bad-context",
        "target": "prompt",
        "risk": "yellow",
        "mechanism": "Context selection was wrong, missing, or too broad.",
        "remedy": "Create a reviewed context-selection lesson before changing prompts.",
    },
    "feedback-wrong-skill": {
        "name": "wrong-skill",
        "target": "skill",
        "risk": "yellow",
        "mechanism": "The run selected the wrong Life OS skill or missed a required skill.",
        "remedy": "Propose a skill-selection lesson and evaluate it against locked cases before skill edits.",
    },
    "feedback-needs-eval": {
        "name": "needs-eval",
        "target": "eval-case",
        "risk": "green",
        "mechanism": "The feedback is concrete enough to become an eval candidate.",
        "remedy": "Draft an eval candidate and keep it separate from locked evals until review.",
    },
    "feedback-too-broad": {
        "name": "too-broad",
        "target": "skill",
        "risk": "yellow",
        "mechanism": "The agent expanded beyond the requested bounded slice.",
        "remedy": "Capture a bounded-scope lesson and test it before changing a skill.",
    },
    "feedback-missed-validation": {
        "name": "missed-validation",
        "target": "eval-case",
        "risk": "yellow",
        "mechanism": "The agent claimed completion without adequate validation evidence.",
        "remedy": "Convert the failure into an eval candidate for validation reporting.",
    },
    "feedback-good-pattern": {
        "name": "good-pattern",
        "target": "project-note",
        "risk": "green",
        "mechanism": "The signal describes behavior worth preserving, not a failure.",
        "remedy": "Keep as a positive pattern candidate unless repeated enough for a broader rule.",
    },
}
LABEL_ALIASES = {value["name"]: key for key, value in FEEDBACK_LABELS.items()}


def feedback_candidate_from_plane(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    issue_id = clean_text(
        payload.get("issue_id") or payload.get("work_item_id") or payload.get("issue") or payload.get("plane_work_item_id"),
        80,
    )
    issue = find_work_item(root, issue_id) if issue_id else {}
    comment = resolve_comment(root, issue_id, payload)
    signal_text = signal_text_from_payload(payload, comment)
    labels = normalize_feedback_labels(
        payload.get("labels")
        or payload.get("label_ids")
        or payload.get("labelIds")
        or issue.get("labelIds")
        or []
    )
    signal_status = clean_text(payload.get("status") or payload.get("state") or issue.get("status"), 80)
    fields = extract_feedback_fields(signal_text)
    target = infer_target(labels, signal_text)
    risk = infer_risk(labels, signal_status, target)
    event_id = stable_candidate_id(issue_id, clean_text(comment.get("id"), 120), labels, signal_status, signal_text)
    candidate = {
        "schema_version": "feedback-event/v1",
        "id": event_id,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "review_status": "candidate",
        "eval_status": "candidate" if target == "eval-case" or "needs-eval" in labels else "none",
        "target": target,
        "risk": risk,
        "source": {
            "surface": "plane",
            "issue_id": issue_id,
            "issue_title": clean_text(issue.get("title"), 240),
            "comment_id": clean_text(comment.get("id"), 120),
            "signal_status": signal_status,
            "labels": labels,
            "url": clean_text(payload.get("url") or payload.get("source_url"), 500),
        },
        "extraction": {
            "wanted": fields.get("wanted") or infer_wanted(issue, signal_text),
            "got": fields.get("got") or first_sentence(signal_text) or "Plane feedback signal was captured.",
            "gap": fields.get("gap") or infer_gap(labels, signal_status, signal_text),
            "failure_mechanism": fields.get("failure_mechanism") or infer_failure_mechanism(labels, signal_status),
            "suggested_remedy": fields.get("remedy") or infer_remedy(labels, target),
        },
        "skill_lens": {
            "status": "candidate",
            "rubric_path": SKILLLENS_RUBRIC_PATH,
            "extractor": "life-os-plane-feedback-flow",
        },
        "governance": {
            "ledger_path": LEDGER_PATH,
            "ledger_review_required": True,
            "ledger_reviewed": False,
            "skill_edits_allowed": False,
            "prompt_edits_allowed": False,
            "alex_approval_required": target in SKILL_TARGETS,
        },
        "proposal": {
            "target_path": "",
            "proposed_skill_diff": "",
            "requires_manual_apply": True,
        },
    }
    return apply_skillopt_gate(candidate)


def save_feedback_candidate(root: Path, candidate: dict[str, Any]) -> dict[str, Any]:
    state = load_feedback_candidates(root)
    candidates = state["candidates"]
    existing = next((item for item in candidates if item.get("id") == candidate.get("id")), None)
    candidate = deepcopy(candidate)
    candidate["updated_at"] = utc_now()
    if existing:
        candidate["created_at"] = existing.get("created_at") or candidate.get("created_at") or utc_now()
        candidates[candidates.index(existing)] = candidate
    else:
        candidates.insert(0, candidate)
    state["updated_at"] = utc_now()
    save_feedback_candidates(root, state)
    return candidate


def review_feedback_candidate(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    candidate_id = clean_text(payload.get("candidate_id") or payload.get("id"), 160)
    if not candidate_id:
        raise ValueError("candidate_id is required")
    state = load_feedback_candidates(root)
    candidate = next((item for item in state["candidates"] if item.get("id") == candidate_id), None)
    if not isinstance(candidate, dict):
        raise ValueError(f"Unknown feedback candidate: {candidate_id}")
    updated = deepcopy(candidate)
    review_status = clean_text(payload.get("review_status"), 40)
    if review_status:
        updated["review_status"] = choice(review_status, REVIEW_STATUSES, updated.get("review_status") or "candidate")
    eval_status = clean_text(payload.get("eval_status"), 40)
    if eval_status:
        if eval_status == "locked" and not bool(payload.get("alex_approved")):
            updated["eval_status"] = "candidate"
        else:
            updated["eval_status"] = choice(eval_status, EVAL_STATUSES, updated.get("eval_status") or "none")
    governance = dict(updated.get("governance") or {})
    if "ledger_reviewed" in payload:
        governance["ledger_reviewed"] = bool(payload.get("ledger_reviewed"))
    if "alex_approved" in payload:
        governance["alex_approved"] = bool(payload.get("alex_approved"))
    governance["skill_edits_allowed"] = False
    governance["prompt_edits_allowed"] = False
    updated["governance"] = governance
    if "locked_eval_refs" in payload:
        updated["locked_eval_refs"] = clean_string_list(payload.get("locked_eval_refs"), 300, 40)
    proposal = dict(updated.get("proposal") or {})
    if "target_path" in payload:
        proposal["target_path"] = clean_text(payload.get("target_path"), 300)
    if "proposed_skill_diff" in payload:
        proposal["proposed_skill_diff"] = clean_text(payload.get("proposed_skill_diff"), 40_000)
    proposal["requires_manual_apply"] = True
    updated["proposal"] = proposal
    updated["updated_at"] = utc_now()
    updated = apply_skillopt_gate(updated)
    state["candidates"][state["candidates"].index(candidate)] = updated
    state["updated_at"] = utc_now()
    save_feedback_candidates(root, state)
    return updated


def load_feedback_candidates(root: Path) -> dict[str, Any]:
    path = feedback_candidates_path(root)
    if not path.exists():
        return {"schema_version": "feedback-candidates/v1", "updated_at": utc_now(), "candidates": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("feedback candidate state must be a JSON object")
    candidates = data.get("candidates") if isinstance(data.get("candidates"), list) else []
    return {
        "schema_version": "feedback-candidates/v1",
        "updated_at": clean_text(data.get("updated_at"), 40) or utc_now(),
        "candidates": [item for item in candidates if isinstance(item, dict)],
    }


def save_feedback_candidates(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    path = feedback_candidates_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = {
        "schema_version": "feedback-candidates/v1",
        "updated_at": clean_text(state.get("updated_at"), 40) or utc_now(),
        "candidates": [item for item in list(state.get("candidates") or []) if isinstance(item, dict)],
    }
    path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return normalized


def feedback_candidates_path(root: Path) -> Path:
    return root / CANDIDATE_STATE_RELATIVE_PATH


def apply_skillopt_gate(candidate: dict[str, Any]) -> dict[str, Any]:
    updated = deepcopy(candidate)
    governance = dict(updated.get("governance") or {})
    proposal = dict(updated.get("proposal") or {})
    locked_refs = clean_string_list(updated.get("locked_eval_refs"), 300, 40)
    blockers: list[str] = []
    if updated.get("review_status") != "accepted":
        blockers.append("candidate is not accepted")
    if not governance.get("ledger_reviewed"):
        blockers.append("feedback ledger has not been reviewed")
    if updated.get("eval_status") != "locked" or not locked_refs:
        blockers.append("no locked eval references")
    if not governance.get("alex_approved"):
        blockers.append("Alex approval is missing")
    if not clean_text(proposal.get("proposed_skill_diff"), 40_000):
        blockers.append("no proposed skill diff")
    target_path = clean_text(proposal.get("target_path"), 300)
    if target_path and not target_path.startswith((".agents/skills/", ".agents/prompts/")):
        blockers.append("target path is not a skill or prompt")
    if not target_path:
        blockers.append("no target path")

    governance["skill_edits_allowed"] = False
    governance["prompt_edits_allowed"] = False
    updated["governance"] = governance
    updated["proposal"] = {**proposal, "requires_manual_apply": True}
    updated["skillopt_gate"] = {
        "protocol_path": SKILLOPT_PROTOCOL_PATH,
        "merge_gate": "blocked" if blockers else "proposal_ready",
        "blockers": blockers,
        "locked_eval_refs": locked_refs,
        "candidate_eval_weight": 0,
        "skill_or_prompt_file_was_changed": False,
        "endpoint_applies_diff": False,
    }
    return updated


def find_work_item(root: Path, issue_id: str) -> dict[str, Any]:
    for item in load_pilot_state(root).get("workItems") or []:
        if isinstance(item, dict) and item.get("id") == issue_id:
            return item
    return {}


def resolve_comment(root: Path, issue_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    comment_id = clean_text(payload.get("comment_id"), 120)
    if issue_id:
        comments = comments_as_history(root, issue_id)
        if comment_id:
            found = next((comment for comment in comments if comment.get("id") == comment_id), None)
            if isinstance(found, dict):
                return found
        if comments:
            return comments[-1]
    return {
        "id": comment_id,
        "comment_html": clean_text(payload.get("comment_html"), 40_000),
        "comment_stripped": clean_text(payload.get("comment_text") or payload.get("comment"), 40_000),
    }


def signal_text_from_payload(payload: dict[str, Any], comment: dict[str, Any]) -> str:
    for value in (
        payload.get("comment_text"),
        payload.get("comment"),
        payload.get("comment_html"),
        comment.get("comment_html"),
        comment.get("comment_stripped"),
    ):
        text = html_to_text(str(value or ""))
        if text:
            return text
    return ""


def extract_feedback_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    key_map = {
        "wanted": "wanted",
        "got": "got",
        "gap": "gap",
        "failure": "failure_mechanism",
        "failure mechanism": "failure_mechanism",
        "mechanism": "failure_mechanism",
        "remedy": "remedy",
        "suggested remedy": "remedy",
    }
    pattern = re.compile(r"(?im)^\s*([a-z][a-z ]{1,30})\s*:\s*(.+?)\s*$")
    for match in pattern.finditer(text):
        key = key_map.get(match.group(1).strip().lower())
        if key and key not in fields:
            fields[key] = match.group(2).strip()
    return fields


def infer_target(labels: list[str], text: str) -> str:
    for label in labels:
        label_id = LABEL_ALIASES.get(label)
        if label_id:
            return FEEDBACK_LABELS[label_id]["target"]
    haystack = text.lower()
    if "eval" in haystack or "validation" in haystack or "провер" in haystack:
        return "eval-case"
    if "skill" in haystack or "скилл" in haystack:
        return "skill"
    if "prompt" in haystack or "инструкц" in haystack:
        return "prompt"
    return "project-note"


def infer_risk(labels: list[str], status: str, target: str) -> str:
    for label in labels:
        label_id = LABEL_ALIASES.get(label)
        if label_id:
            return FEEDBACK_LABELS[label_id]["risk"]
    if target in SKILL_TARGETS or status.lower() in {"rejected", "blocked"}:
        return "yellow"
    return "green"


def infer_wanted(issue: dict[str, Any], text: str) -> str:
    acceptance = clean_text(issue.get("acceptance"), 1000)
    if acceptance:
        return acceptance
    title = clean_text(issue.get("title"), 240)
    return f"Handle Plane work item `{title}` according to acceptance." if title else first_sentence(text)


def infer_gap(labels: list[str], status: str, text: str) -> str:
    if labels:
        mechanisms = [FEEDBACK_LABELS[LABEL_ALIASES[label]]["mechanism"] for label in labels if label in LABEL_ALIASES]
        if mechanisms:
            return mechanisms[0]
    if status.lower() in {"rejected", "blocked"}:
        return f"Plane status `{status}` marks the result as not accepted."
    return first_sentence(text) or "Feedback requires review before it becomes durable behavior."


def infer_failure_mechanism(labels: list[str], status: str) -> str:
    mechanisms = [FEEDBACK_LABELS[LABEL_ALIASES[label]]["mechanism"] for label in labels if label in LABEL_ALIASES]
    if mechanisms:
        return " ".join(dict.fromkeys(mechanisms))
    if status.lower() in {"rejected", "blocked"}:
        return f"Plane review status `{status}` indicates a failed or blocked run."
    return "No stable failure mechanism inferred yet; keep as a candidate."


def infer_remedy(labels: list[str], target: str) -> str:
    remedies = [FEEDBACK_LABELS[LABEL_ALIASES[label]]["remedy"] for label in labels if label in LABEL_ALIASES]
    if remedies:
        return " ".join(dict.fromkeys(remedies))
    if target in SKILL_TARGETS:
        return "Draft a proposed diff, then gate it through reviewed ledger, locked evals, and Alex approval."
    if target == "eval-case":
        return "Draft an eval candidate; lock it only after explicit review."
    return "Keep the feedback as a project note or ledger candidate until repeated."


def normalize_feedback_labels(value: Any) -> list[str]:
    raw_values = value if isinstance(value, list) else [value]
    labels: list[str] = []
    for raw in raw_values:
        text = clean_text(raw, 80).lower()
        if not text:
            continue
        label_id = text if text in FEEDBACK_LABELS else LABEL_ALIASES.get(text)
        if not label_id:
            continue
        name = FEEDBACK_LABELS[label_id]["name"]
        if name not in labels:
            labels.append(name)
    return labels


def stable_candidate_id(issue_id: str, comment_id: str, labels: list[str], status: str, text: str) -> str:
    raw = "\n".join([issue_id, comment_id, ",".join(labels), status, text[:1000]])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"feedback_{digest}"


def html_to_text(text: str) -> str:
    spaced = re.sub(r"(?i)<br\s*/?>", "\n", text)
    spaced = re.sub(r"(?i)</(?:p|div|li|h[1-6]|blockquote)>", "\n", spaced)
    stripped = re.sub(r"<[^>]+>", "", spaced)
    unescaped = html.unescape(stripped)
    compact = re.sub(r"[ \t]+\n", "\n", unescaped)
    compact = re.sub(r"\n{3,}", "\n\n", compact)
    return compact.strip()


def first_sentence(text: str) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if not compact:
        return ""
    match = re.search(r"(.{1,240}?[.!?])(?:\s|$)", compact)
    return match.group(1).strip() if match else compact[:240]


def clean_text(value: Any, limit: int = 1000) -> str:
    if value is None:
        return ""
    return str(value).replace("\x00", "").strip()[:limit]


def clean_string_list(value: Any, item_limit: int, max_items: int) -> list[str]:
    if not isinstance(value, list):
        return []
    cleaned: list[str] = []
    for item in value[:max_items]:
        text = clean_text(item, item_limit)
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def choice(value: Any, allowed: set[str], fallback: str) -> str:
    text = clean_text(value, 80)
    return text if text in allowed else fallback


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
