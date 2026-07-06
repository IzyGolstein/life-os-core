"""Provider-neutral Life OS agent bridge endpoints for Plane UI."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .agent_state import (
    append_wiki_exchange,
    create_issue_agent_plan,
    request_cancel_issue_agent_run,
    retry_issue_agent_run,
    wiki_thread_payload,
)
from .agent_context import build_agent_context_packet, render_agent_context_packet, tenant_project_context_files
from .context import preview_context
from .feedback_flow import feedback_candidate_from_plane, review_feedback_candidate, save_feedback_candidate
from .pilot_state import load_pilot_state
from .providers import normalize_provider, preview_provider
from .tenant_store import (
    bootstrap_tenant,
    ingest_project_file_context,
    tenant_context_preview,
    upsert_profile,
    upsert_project,
)

WORKSPACE_SLUG = "life-os"
PROJECT_ID = "life-os-plane"
DEFAULT_TENANT_ID = "local-default"
DEFAULT_CODEX_TIMEOUT_SECONDS = 1800
AGENT_SYSTEM_REPOS = Path("agent-system/repos.yaml")
DEFAULT_SKILLS = [
    "codex-project-governance",
    "coding-repo-onboarding",
    "coding-feature-implementation",
    "coding-test-first",
    "coding-provider-adapter",
]
RESEARCH_SKILLS = [
    "research-synthesis",
]
PRODUCT_VALIDATION_SKILLS = [
    "product-idea-triage",
    "product-discovery-research",
    "product-experiment-design",
]
FEEDBACK_LEARNING_SKILLS = [
    "life-os-learn-from-feedback",
    "life-os-dream-review",
]
WIKI_CORE_CONTEXT_FILES = [
    "profile.md",
    "notes/answer-contract.md",
    "notes/user/personal_model.md",
    "notes/user/answer_preferences.md",
    "notes/user/durable_facts.md",
    "notes/user/career_constraints.md",
    "notes/anti-patterns.md",
    "answers/question-ledger.md",
]
WIKI_PROJECT_CONTEXT_GLOBS = [
    "projects/*.md",
    "projects/*/_index.md",
    "projects/*/questions.md",
    "projects/*/decisions.md",
    "projects/*/progress.md",
]
PRODUCT_KEYWORDS = (
    "product",
    "продукт",
    "idea",
    "идея",
    "feature",
    "фича",
    "user scenario",
    "use case",
    "сценар",
    "validate",
    "validation",
    "валидац",
    "experiment",
    "эксперимент",
    "prototype",
    "прототип",
    "market",
    "competitor",
    "конкурент",
)
RESEARCH_KEYWORDS = (
    "research",
    "исслед",
    "найди",
    "найти",
    "поиск",
    "literature",
    "литератур",
    "source",
    "источник",
    "evidence",
    "доказатель",
    "competitor",
    "конкурент",
    "рынок",
    "market",
    "ai economics",
)
IMPLEMENTATION_KEYWORDS = (
    "backend",
    "frontend",
    "ui",
    "ux",
    "api",
    "repo",
    "repository",
    "код",
    "code",
    "bug",
    "баг",
    "fix",
    "почини",
    "исправ",
    "implement",
    "реализ",
    "test",
    "тест",
    "provider",
    "adapter",
    "codex",
    "claude",
    "plane integration",
    "интеграц",
)
NO_CODE_EXECUTION_KEYWORDS = (
    "do not edit code",
    "do not edit files",
    "do not change code",
    "research task only",
    "research only",
    "не редактируй код",
    "не меняй код",
    "не редактировать код",
    "не менять код",
)
FEEDBACK_LEARNING_KEYWORDS = (
    "feedback",
    "фидбек",
    "обратн",
    "skilllens",
    "skillopt",
    "skill lens",
    "skill opt",
    "skill-learning",
    "skill learning",
    "skill improvement",
    "skill promotion",
    "skill candidate",
    "candidate flow",
    "candidate",
    "trajectory",
    "eval",
    "evaluation",
    "golden",
    "rubric",
    "prompt improvement",
    "prompt optimization",
)
TEXT_REWRITE_KEYWORDS = (
    "перепис",
    "переформулир",
    "черновик",
    "драфт",
    "draft",
    "rewrite",
    "rephrase",
    "write text",
    "написать текст",
    "полноценный текст",
    "нормальное состояние",
    "нормальный текст",
)
CAREER_ADMISSIONS_KEYWORDS = (
    "master",
    "masters",
    "магистр",
    "магистрат",
    "phd",
    "аспирант",
    "university",
    "университет",
    "program",
    "программа",
    "admission",
    "admissions",
    "поступ",
    "career",
    "карьер",
    "relocation",
    "релокац",
)
PERSONAL_OS_KEYWORDS = (
    "second brain",
    "life os",
    "personal operating",
    "wiki",
    "knowledge",
    "знани",
    "личн",
    "контекст",
    "обо мне",
)
ARCHITECTURE_KEYWORDS = (
    "architecture",
    "архитектур",
    "prod",
    "прод",
    "production",
    "инфраструкт",
    "docker",
    "compose",
    "tenant",
    "multi-tenant",
    "storage",
    "infra",
    "backend",
    "runtime",
    "security",
    "auth",
)
QUALITY_SMOKE_CASES = [
    {
        "id": "masters",
        "label": "Masters strategy",
        "task": "Помоги выбрать стратегию поиска магистратур по AI/ML в Европе с учетом моего профиля, рисков и бюджета.",
        "prompt": "Нужен конкретный план отбора программ, критерии, где мои данные важны, и какие вопросы надо уточнить.",
        "expected_skills": ["answer-harness", "career-risk-strategy", "academic-cv-admissions"],
        "keywords": ["магистр", "program", "поступ", "университет"],
    },
    {
        "id": "phd",
        "label": "PhD route",
        "task": "Оцени, стоит ли мне искать PhD/RA позиции по AI economics и ML как путь релокации.",
        "prompt": "Нужен трезвый разбор вариантов, рисков 2026 и следующего шага.",
        "expected_skills": ["answer-harness", "career-risk-strategy", "academic-cv-admissions", "research-synthesis"],
        "keywords": ["phd", "ra", "релокац", "research"],
    },
    {
        "id": "ai-economics",
        "label": "AI economics",
        "task": "Собери позиционирование и исследовательские вопросы по AI economics, которые подходят моему профилю.",
        "prompt": "Ответ должен использовать мои старые заметки и отделять идеи от проверяемых research questions.",
        "expected_skills": ["answer-harness", "research-synthesis"],
        "keywords": ["ai economics", "research", "вопрос", "эконом"],
    },
    {
        "id": "research-literature",
        "label": "Research literature",
        "task": "Помоги сформулировать поиск литературы по агентам, second brain и AI-assisted wiki.",
        "prompt": "Нужны поисковые запросы, критерии источников и способ проверить выводы.",
        "expected_skills": ["answer-harness", "research-synthesis"],
        "keywords": ["literature", "источник", "wiki", "agent"],
    },
    {
        "id": "second-brain-prod",
        "label": "Second brain production",
        "task": "Что мне не хватает, чтобы закончить реализацию second brain и катнуть его в прод?",
        "prompt": "Нужен короткий, практичный, инфраструктурный план без лишней теории.",
        "expected_skills": ["answer-harness", "personal-operating-system", "architecture-boundary-review"],
        "keywords": ["second brain", "prod", "backend", "storage"],
    },
]
QUALITY_GENERIC_PHRASES = (
    "Разложить запрос на 2-4 проверяемых подзадачи",
    "Какой формат результата нужен",
    "Name the relevant context/files",
    "short Plane item",
    "уточнить ожидаемый результат",
    "clarify the expected result",
)


def handle_agent_post(root: Path, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    if path in {
        f"/api/workspaces/{WORKSPACE_SLUG}/ai-assistant/",
        f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/ai-assistant/",
    }:
        return 200, plane_ai_assistant(root, payload)
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/rephrase-grammar/":
        return 200, plane_editor_assistant(root, payload)
    if path == "/api/life-os/wiki-agent/thread":
        return 200, wiki_thread_payload(
            root,
            clean_text(payload.get("page_id"), ""),
            clean_text(payload.get("selected_text"), ""),
            clean_text(payload.get("selection_anchor"), ""),
        )
    if path == "/api/life-os/wiki-agent/ask":
        return 200, wiki_agent_ask(root, payload)
    if path == "/api/life-os/chat/message":
        from .chat_bridge import chat_message

        response = chat_message(root, payload)
        return (200 if response.get("ok") else 400), response
    if path == "/api/life-os/chat/start":
        from .chat_bridge import chat_start

        response = chat_start(root, payload)
        return (202 if response.get("run", {}).get("status") == "running" else 200 if response.get("ok") else 400), response
    if path == "/api/life-os/git/status":
        from .git_bridge import git_status_payload

        return 200, git_status_payload(root, payload)
    if path == "/api/life-os/git/commit":
        from .git_bridge import git_commit_payload

        return 200, git_commit_payload(root, payload)
    if path == "/api/life-os/tenants/bootstrap":
        return 200, {"ok": True, "state": bootstrap_tenant(root, payload)}
    if path == "/api/life-os/knowledge/projects/upsert":
        return 200, upsert_project(root, payload)
    if path == "/api/life-os/knowledge/profile/upsert":
        return 200, upsert_profile(root, payload)
    if path == "/api/life-os/knowledge/project-files/ingest":
        return 200, ingest_project_file_context(root, payload)
    if path == "/api/life-os/knowledge/context-preview":
        return 200, tenant_context_preview(root, payload)
    if path == "/api/life-os/agent-context/preview":
        return 200, agent_context_preview(root, payload)
    if path == "/api/life-os/quality/smoke":
        return 200, quality_smoke(root, payload)
    if path == "/api/life-os/agent-runs/preflight":
        return 200, issue_agent_preflight(root, payload)
    if path == "/api/life-os/agent-runs/start":
        return 200, issue_agent_start(root, payload)
    if path == "/api/life-os/agent-runs/cancel":
        return 200, issue_agent_cancel(root, payload)
    if path == "/api/life-os/agent-runs/retry":
        return 200, issue_agent_retry(root, payload)
    if path == "/api/life-os/feedback/candidates/from-plane":
        return 200, plane_feedback_candidate(root, payload)
    if path == "/api/life-os/feedback/candidates/review":
        return 200, plane_feedback_review(root, payload)
    if path == "/api/tickets/from-plane":
        return 200, ticket_from_plane(root, payload)
    if path == "/api/runs/preview":
        return 200, run_preview(root, payload)
    if path == "/api/runs/handoff":
        return 200, run_handoff(root, payload)
    if path == "/api/ask-record":
        return 200, ask_record(root, payload)
    return None


def issue_agent_preflight(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    from .plane_assets import create_comment

    requested_issue_id = clean_text(payload.get("issue_id"), "")
    if not requested_issue_id:
        raise ValueError("issue_id is required")
    provider = resolve_provider(payload)
    sandbox = normalize_sandbox(clean_text(payload.get("sandbox"), "workspace-write"))
    tenant_scope = clean_text(payload.get("tenant_id"), "")
    tenant_id = tenant_scope or DEFAULT_TENANT_ID
    requested_project_id = clean_text(payload.get("project_id"), "")
    issue = find_pilot_work_item(root, requested_issue_id, scope=tenant_scope or None, project_id=requested_project_id or None)
    issue_id = clean_text(issue.get("id"), requested_issue_id) or requested_issue_id
    project_id = clean_text(issue.get("projectId") or issue.get("project_id") or requested_project_id, PROJECT_ID) or PROJECT_ID
    title = clean_text(issue.get("title") or issue.get("name"), issue_id)
    description = clean_text(issue.get("description"), "")
    acceptance = clean_text(issue.get("acceptance"), "")
    inferred_context_query = "\n\n".join(item for item in [title, description, acceptance] if item)
    context_query = clean_text(payload.get("context_query") or issue.get("contextQuery"), inferred_context_query or title)
    extra_instructions = clean_text(payload.get("extra_instructions"), "")
    skill_ids = infer_relevant_skills(title, description, acceptance, context_query, extra_instructions)
    context_profile = payload.get("context_profile") if isinstance(payload.get("context_profile"), str) else None
    context = preview_context(root, context_query, context_profile)
    context_packet = build_agent_context_packet(
        root,
        surface="issue_preflight",
        tenant_id=tenant_id,
        project_id=project_id,
        query=context_query,
        context_profile=context_profile,
    )
    provider_preview = preview_provider(provider, root)
    validation = "Run the smallest relevant local validation and report exact output."
    plan = {
        "schema_version": "run-plan/v1",
        "issueId": issue_id,
        "tenantId": tenant_id,
        "projectId": project_id,
        "title": title,
        "provider": provider,
        "providerReady": provider_preview.installed,
        "sandbox": sandbox,
        "contextQuery": context_query,
        "contextProfile": context.profile,
        "webResearchPolicy": "model_decides",
        "includedContext": list(context.included),
        "excludedContext": list(context.excluded),
        "agentContextSchema": context_packet["schema_version"],
        "projectContextFiles": context_packet["project_context_files"],
        "skills": [resolved_skill(skill) for skill in skill_ids],
        "skillIds": skill_ids,
        "acceptance": acceptance,
        "validation": validation,
        "questions": infer_preflight_questions(title, description, acceptance),
        "risks": infer_preflight_risks(provider, sandbox, context),
        "extraInstructions": extra_instructions,
    }
    source_prompt = render_issue_agent_source_prompt(issue_id, title, description, acceptance, context_query)
    run = create_issue_agent_plan(root, issue_id, provider=provider, source_prompt=source_prompt, plan=plan)
    comment = create_comment(
        root,
        issue_id,
        {
            "comment_html": render_preflight_comment_html(run, plan),
            "project_id": project_id,
            "tenant_id": tenant_scope,
            "external_source": "life-os-agent-preflight",
            "external_id": run["id"],
        },
    )
    return {"ok": True, "run": run, "plan": plan, "comment": {"id": comment["id"]}}


def agent_context_preview(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    surface = clean_text(payload.get("surface"), "issue_run")
    tenant_id = clean_text(payload.get("tenant_id"), DEFAULT_TENANT_ID)
    project_id = clean_text(payload.get("project_id"), PROJECT_ID)
    query = clean_text(payload.get("query") or payload.get("prompt") or payload.get("selected_text"), "")
    selected_text = clean_text(payload.get("selected_text"), "")
    include_project_attachments = bool(payload.get("include_project_attachments"))
    raw_attachment_ids = payload.get("selected_attachment_ids")
    selected_attachment_ids = [
        clean_text(item, "")
        for item in (raw_attachment_ids if isinstance(raw_attachment_ids, list) else [])
        if clean_text(item, "")
    ]
    if surface == "wiki_selection":
        skills = infer_wiki_answer_skills(query, selected_text)
    else:
        skills = infer_relevant_skills(
            clean_text(payload.get("title"), query),
            clean_text(payload.get("description"), ""),
            clean_text(payload.get("acceptance"), ""),
            query,
            clean_text(payload.get("extra_instructions"), ""),
        )
    packet = build_agent_context_packet(
        root,
        surface=surface,
        tenant_id=tenant_id,
        project_id=project_id,
        query=f"{query}\n{selected_text}".strip(),
        context_profile=payload.get("context_profile") if isinstance(payload.get("context_profile"), str) else None,
        include_project_attachments=include_project_attachments,
    )
    tenant_preview = tenant_context_preview(root, {"tenant_id": tenant_id, "project_id": project_id})
    attachments = [item for item in list(tenant_preview.get("attachments") or []) if isinstance(item, dict)]
    selected_id_set = set(selected_attachment_ids)
    selected_files = [
        attachment
        for attachment in attachments
        if str(attachment.get("id") or "") in selected_id_set
    ]
    return {
        "ok": True,
        "schema_version": "life-os-agent-context-preview/v1",
        "surface": surface,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "query": query,
        "selected_text": selected_text,
        "context_profile": packet.get("context_profile"),
        "skills": [resolved_skill(skill) for skill in skills],
        "skill_ids": skills,
        "markdown": packet.get("included_context") or [],
        "excluded_markdown": packet.get("excluded_context") or [],
        "project_files_mode": "all_project_files" if include_project_attachments else "explicit_selection",
        "selected_project_files": selected_files,
        "available_project_files": attachments,
        "packet": packet,
    }


def issue_agent_start(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    from .plane_assets import start_issue_agent_run

    run_id = clean_text(payload.get("run_id"), "")
    if not run_id:
        raise ValueError("run_id is required")
    run = start_issue_agent_run(root, run_id)
    return {"ok": True, "run": run}


def issue_agent_cancel(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    run_id = clean_text(payload.get("run_id"), "")
    if not run_id:
        raise ValueError("run_id is required")
    run = request_cancel_issue_agent_run(root, run_id)
    return {"ok": True, "run": run}


def issue_agent_retry(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    run_id = clean_text(payload.get("run_id"), "")
    if not run_id:
        raise ValueError("run_id is required")
    run = retry_issue_agent_run(root, run_id)
    return {"ok": True, "run": run}


def quality_smoke(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    provider = resolve_provider(payload)
    execute_provider = should_execute_codex(payload)
    include_responses = bool(payload.get("include_responses"))
    selected_ids = [clean_text(item, "") for item in payload.get("case_ids", [])] if isinstance(payload.get("case_ids"), list) else []
    cases = [case for case in QUALITY_SMOKE_CASES if not selected_ids or case["id"] in selected_ids]
    if not cases:
        raise ValueError("No quality smoke cases matched case_ids.")

    results = []
    for case in cases:
        task = str(case["task"])
        prompt = str(case["prompt"])
        skills = infer_work_item_ai_skills(task, prompt)
        internal_context = build_work_item_ai_context(root, task, prompt, skills)
        if execute_provider:
            agent_result = agent_draft_response(
                root,
                provider,
                "work_item_draft",
                task,
                prompt,
                internal_context=internal_context,
                execute=True,
                allow_fallback=False,
            )
        else:
            preview_prompt = build_ai_prompt("work_item_draft", task, prompt, internal_context=internal_context)
            agent_result = {
                "response": "",
                "execution": "dry_run",
                "run_path": "",
                "log_path": "",
                "execution_error": "",
                "prompt_chars": str(len(preview_prompt)),
            }
        evaluation = evaluate_quality_case(case, skills, agent_result, response_checked=execute_provider)
        results.append(
            {
                "id": case["id"],
                "label": case["label"],
                "ok": evaluation["ok"],
                "score": evaluation["score"],
                "flags": evaluation["flags"],
                "response_checked": execute_provider,
                "provider": provider,
                "execution": agent_result.get("execution", ""),
                "execution_error": agent_result.get("execution_error", ""),
                "skills": skills,
                "expected_skills": list(case.get("expected_skills") or []),
                "run_path": agent_result.get("run_path", ""),
                "log_path": agent_result.get("log_path", ""),
                "response_preview": clean_text(agent_result.get("response"), "")[:1200],
                **({"response": agent_result.get("response", "")} if include_responses else {}),
            }
        )

    summary = {
        "total": len(results),
        "passed": sum(1 for item in results if item["ok"]),
        "failed": sum(1 for item in results if not item["ok"]),
        "response_checked": execute_provider,
    }
    artifact = write_quality_smoke_artifact(root, provider, execute_provider, results, summary)
    return {
        "ok": summary["failed"] == 0,
        "provider": provider,
        "dry_run": not execute_provider,
        "summary": summary,
        "cases": results,
        "artifact_path": artifact,
        "artifact_url": f"/life-files/{artifact}" if artifact else "",
    }


def evaluate_quality_case(
    case: dict[str, Any],
    skills: list[str],
    result: dict[str, str],
    *,
    response_checked: bool,
) -> dict[str, Any]:
    flags: list[str] = []
    missing = [skill for skill in list(case.get("expected_skills") or []) if skill not in skills]
    if missing:
        flags.append("missing_skills:" + ",".join(missing))
    if response_checked:
        response = clean_text(result.get("response"), "")
        execution_error = clean_text(result.get("execution_error"), "")
        if result.get("execution") != "codex_cli":
            flags.append(f"provider_not_executed:{result.get('execution') or 'unknown'}")
        if execution_error:
            flags.append("execution_error")
        if len(response) < 500:
            flags.append("too_short")
        if any(phrase.lower() in response.lower() for phrase in QUALITY_GENERIC_PHRASES):
            flags.append("generic_template")
        keywords = [str(item).lower() for item in list(case.get("keywords") or [])]
        if keywords and not any(keyword in response.lower() for keyword in keywords):
            flags.append("topic_drift")
    score = max(0, 100 - 25 * len(flags))
    return {"ok": not flags, "score": score, "flags": flags}


def write_quality_smoke_artifact(
    root: Path,
    provider: str,
    execute_provider: bool,
    results: list[dict[str, Any]],
    summary: dict[str, Any],
) -> str:
    run_dir = root / "projects/life-os/runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    path = unique_path(run_dir / f"{utc_stamp()}-quality-smoke-{provider}.json")
    payload = {
        "schema_version": "life-os-quality-smoke/v1",
        "provider": provider,
        "execute_provider": execute_provider,
        "summary": summary,
        "cases": results,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return root_rel(root, path)


def plane_feedback_candidate(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    candidate = feedback_candidate_from_plane(root, payload)
    created = bool(payload.get("create"))
    if created:
        candidate = save_feedback_candidate(root, candidate)
    return {
        "ok": True,
        "dry_run": not created,
        "candidate": candidate,
        "changed_files": [] if not created else ["projects/life-os/artifacts/feedback-candidates.json"],
    }


def plane_feedback_review(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    candidate = review_feedback_candidate(root, payload)
    return {
        "ok": True,
        "candidate": candidate,
        "changed_files": ["projects/life-os/artifacts/feedback-candidates.json"],
        "skill_or_prompt_file_changed": False,
    }


def plane_ai_assistant(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    provider = resolve_provider(payload)
    task = clean_text(payload.get("task"), "Help with this Plane item.")
    prompt = clean_text(payload.get("prompt"), "")
    skill_ids = infer_work_item_ai_skills(task, prompt)
    internal_context = build_work_item_ai_context(root, task, prompt, skill_ids)
    result = agent_draft_response(
        root,
        provider,
        "work_item_draft",
        task,
        prompt,
        internal_context=internal_context,
        execute=should_execute_codex(payload),
        allow_fallback=not bool(payload.get("require_provider")),
    )
    return {
        "provider": provider,
        "skills": skill_ids,
        "response": result["response"],
        "response_html": markdownish_to_html(result["response"]),
        "execution": result["execution"],
        "run_path": result.get("run_path") or "",
        "execution_error": result.get("execution_error") or "",
    }


def plane_editor_assistant(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    provider = resolve_provider(payload)
    task = clean_text(payload.get("task") or payload.get("prompt"), "Improve this selected text.")
    selected = clean_text(payload.get("text_input"), "")
    prompt = clean_text(payload.get("prompt") or payload.get("query"), "")
    result = agent_draft_response(root, provider, "wiki_selection", task, selected, user_prompt=prompt, execute=should_execute_codex(payload))
    return {
        "provider": provider,
        "response": result["response"],
        "response_html": markdownish_to_html(result["response"]),
        "execution": result["execution"],
        "run_path": result.get("run_path") or "",
        "execution_error": result.get("execution_error") or "",
    }


def wiki_agent_ask(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    provider = resolve_provider(payload)
    page_id = clean_text(payload.get("page_id"), "")
    selected = clean_text(payload.get("selected_text") or payload.get("text_input"), "")
    selection_anchor = clean_text(payload.get("selection_anchor"), "")
    prompt = clean_text(payload.get("prompt") or payload.get("query") or payload.get("task"), "Помоги с выделенным фрагментом")
    depth = normalize_wiki_depth(clean_text(payload.get("depth"), "instant"))
    thread = wiki_thread_payload(root, page_id, selected, selection_anchor)["thread"]
    tenant_id = clean_text(payload.get("tenant_id"), "")
    project_id = clean_text(payload.get("project_id") or payload.get("project_slug"), "")
    internal_context = build_wiki_agent_context(root, page_id, selected, prompt, depth, thread, tenant_id=tenant_id, project_id=project_id)
    result = agent_draft_response(
        root,
        provider,
        "wiki_selection",
        prompt,
        selected,
        user_prompt=prompt,
        internal_context=internal_context,
        execute=should_execute_codex(payload),
        allow_fallback=False,
    )
    response_html = markdownish_to_html(result["response"])
    exchange = append_wiki_exchange(
        root,
        page_id=page_id,
        selected_text=selected,
        selection_anchor=selection_anchor,
        prompt=prompt,
        depth=depth,
        provider=provider,
        response=result["response"],
        response_html=response_html,
        run_path=result.get("run_path") or "",
    )
    return {
        "provider": provider,
        "response": result["response"],
        "response_html": response_html,
        "execution": result["execution"],
        "run_path": result.get("run_path") or "",
        "execution_error": result.get("execution_error") or "",
        "depth": depth,
        "thread": exchange["thread"],
        "run": exchange["run"],
    }


def normalize_wiki_depth(value: str) -> str:
    return value if value in {"instant", "minute", "deep"} else "instant"


def render_wiki_depth_instruction(depth: str) -> str:
    if depth == "deep":
        return "Depth mode: deep. Spend the response budget on careful reasoning, alternatives, and failure modes before the final recommendation."
    if depth == "minute":
        return "Depth mode: minute. Think through the selected material before answering, but keep the result compact and directly usable."
    return "Depth mode: instant. Answer quickly and directly; avoid unnecessary analysis."


def render_thread_prompt_context(thread: dict[str, Any]) -> str:
    messages = [message for message in list(thread.get("messages") or []) if isinstance(message, dict)]
    if not messages:
        return ""
    rows = []
    for message in messages[-8:]:
        role = "Agent" if message.get("role") == "agent" else "User"
        rows.append(f"{role}: {clean_text(message.get('text'), '')[:1200]}")
    return "Previous chat:\n" + "\n".join(rows)


def build_wiki_agent_context(
    root: Path,
    page_id: str,
    selected_text: str,
    user_question: str,
    depth: str,
    thread: dict[str, Any],
    *,
    tenant_id: str = "",
    project_id: str = "",
) -> str:
    skills = infer_wiki_answer_skills(user_question, selected_text)
    packet = build_agent_context_packet(
        root,
        surface="wiki_selection",
        tenant_id=tenant_id,
        project_id=project_id,
        query=f"{user_question}\n{selected_text}".strip(),
        include_project_attachments=False,
    )
    blocks = [
        render_agent_context_packet(packet, title="Life OS wiki answer context"),
        "",
        "## Answer mode",
        render_wiki_depth_instruction(depth),
        "",
        "## Relevant skills",
        "\n".join(f"- {skill}: .agents/skills/{skill}/SKILL.md" for skill in skills),
        "",
        render_context_files(root, [f".agents/skills/{skill}/SKILL.md" for skill in skills], max_chars=1400),
        "",
        "## Core personal context",
        render_context_files(root, WIKI_CORE_CONTEXT_FILES, max_chars=2200),
        "",
        "## Retrieved active Markdown hits",
        render_retrieved_context(root, user_question, selected_text),
        "",
        "## Project map",
        render_project_context(root, user_question, selected_text),
        "",
        "## Current wiki page",
        render_wiki_page_context(root, page_id),
        "",
        "## Thread history for this exact wiki selection",
        render_thread_prompt_context(thread) or "_none_",
        "",
        "## Latest user question",
        user_question or "_empty_",
        "",
        "## Selected text",
        selected_text[:4000] or "_empty_",
    ]
    return "\n".join(block for block in blocks if block is not None).strip()


def infer_wiki_answer_skills(user_question: str, selected_text: str) -> list[str]:
    haystack = f"{user_question}\n{selected_text}".lower()
    skills = ["answer-harness"]
    if any(token in haystack for token in PERSONAL_OS_KEYWORDS) or "проект" in haystack:
        skills.append("personal-operating-system")
    if any(token in haystack for token in CAREER_ADMISSIONS_KEYWORDS):
        skills.append("career-risk-strategy")
        skills.append("academic-cv-admissions")
    if any(token in haystack for token in ("research", "исслед", "paper", "литератур", "source", "источник", "ai economics", "экономик")):
        skills.append("research-synthesis")
    if any(token in haystack for token in ("ml", "causal", "uplift", "model", "модель", "машин")):
        skills.append("ml-research-review")
    if any(token in haystack for token in ("product", "продукт", "ux", "ui", "пользоват", "market", "конкурент")):
        skills.append("product-idea-triage")
    return list(dict.fromkeys(skills))


def infer_work_item_ai_skills(task: str, prompt: str) -> list[str]:
    haystack = f"{task}\n{prompt}".lower()
    skills: list[str] = []
    if any(token in haystack for token in TEXT_REWRITE_KEYWORDS):
        skills.append("answer-harness")
    if any(token in haystack for token in PERSONAL_OS_KEYWORDS) or "проект" in haystack:
        skills.append("answer-harness")
        skills.append("personal-operating-system")
    if any(token in haystack for token in CAREER_ADMISSIONS_KEYWORDS):
        skills.extend(["answer-harness", "career-risk-strategy", "academic-cv-admissions"])
    if any(token in haystack for token in RESEARCH_KEYWORDS):
        skills.extend(["answer-harness", "research-synthesis"])
    if any(token in haystack for token in ("ml", "causal", "uplift", "model", "модель", "машин")):
        skills.append("ml-research-review")
    if any(token in haystack for token in PRODUCT_KEYWORDS):
        skills.append("answer-harness")
        skills.extend(PRODUCT_VALIDATION_SKILLS)
    if any(token in haystack for token in ARCHITECTURE_KEYWORDS):
        skills.extend(["architecture-boundary-review", "coding-security-sanity"])
    if any(token in haystack for token in IMPLEMENTATION_KEYWORDS) and not any(
        token in haystack for token in NO_CODE_EXECUTION_KEYWORDS
    ):
        skills.extend(["coding-repo-onboarding", "coding-feature-implementation", "coding-test-first"])
    if not skills:
        skills.append("answer-harness")
    return list(dict.fromkeys(skills))


def build_work_item_ai_context(root: Path, task: str, prompt: str, skills: list[str]) -> str:
    blocks = [
        "## Relevant skills",
        "\n".join(f"- {skill}: .agents/skills/{skill}/SKILL.md" for skill in skills),
        "",
        render_context_files(root, [f".agents/skills/{skill}/SKILL.md" for skill in skills], max_chars=1400),
    ]
    if any(skill in skills for skill in ("answer-harness", "personal-operating-system", "career-risk-strategy")):
        blocks.extend(
            [
                "",
                "## Core personal context",
                render_context_files(root, WIKI_CORE_CONTEXT_FILES, max_chars=1800),
            ]
        )
    retrieved = render_retrieved_context(root, task, prompt)
    if retrieved and retrieved != "_none_":
        blocks.extend(["", "## Retrieved active Markdown hits", retrieved])
    return "\n".join(block for block in blocks if block is not None).strip()


def project_context_file_names(root: Path, project_id: str) -> list[str]:
    return [
        f"{item['filename']} ({item['extraction_status']})"
        for item in tenant_project_context_files(root, DEFAULT_TENANT_ID, project_id)
        if item.get("filename")
    ]


def render_context_files(root: Path, paths: list[str], *, max_chars: int) -> str:
    blocks = []
    for rel in paths:
        text = read_context_file(root, rel, max_chars=max_chars)
        if text:
            blocks.append(f"### {rel}\n{text}")
    return "\n\n".join(blocks) if blocks else "_none_"


def read_context_file(root: Path, rel: str, *, max_chars: int) -> str:
    if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        return ""
    path = root / rel
    if not path.exists() or not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return ""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "\n...[truncated]"


def render_project_context(root: Path, user_question: str, selected_text: str) -> str:
    candidates: list[Path] = []
    for pattern in WIKI_PROJECT_CONTEXT_GLOBS:
        candidates.extend(sorted(root.glob(pattern)))
    unique: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        unique.append(path)
    query = f"{user_question}\n{selected_text}".lower()
    ranked = sorted(unique, key=lambda path: project_context_score(path, query), reverse=True)[:18]
    blocks = []
    for path in ranked:
        rel = root_rel(root, path)
        text = read_context_file(root, rel, max_chars=1200)
        if text:
            blocks.append(f"### {rel}\n{text}")
    return "\n\n".join(blocks) if blocks else "_none_"


def render_retrieved_context(root: Path, user_question: str, selected_text: str) -> str:
    query = f"{user_question}\n{selected_text}".lower()
    tokens = retrieval_tokens(query)
    age_query = any(token in query for token in ("сколько", "возраст", "лет", "года", "age", "old"))
    candidates = active_markdown_candidates(root)
    scored: list[tuple[int, Path, str]] = []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        score = retrieval_score(text, path, tokens, age_query)
        if score <= 0:
            continue
        scored.append((score, path, text))
    scored.sort(key=lambda item: (item[0], -len(item[1].parts)), reverse=True)
    blocks = []
    for _score, path, text in scored[:10]:
        rel = root_rel(root, path)
        snippet = retrieval_snippet(text, tokens, age_query, max_chars=1000)
        if snippet:
            blocks.append(f"### {rel}\n{snippet}")
    return "\n\n".join(blocks) if blocks else "_none_"


def active_markdown_candidates(root: Path) -> list[Path]:
    roots = [
        root / "profile.md",
        root / "tasks.md",
        root / "notes",
        root / "projects",
        root / "answers",
        root / "inbox",
    ]
    candidates: list[Path] = []
    for item in roots:
        if item.is_file() and item.suffix == ".md":
            candidates.append(item)
        elif item.is_dir():
            candidates.extend(sorted(item.rglob("*.md")))
    excluded_parts = {"artifacts", "runs", "generated", "vendor", ".git", "node_modules"}
    return [
        path
        for path in candidates
        if not any(part in excluded_parts for part in path.relative_to(root).parts)
        and "local-infra" not in path.relative_to(root).parts
    ]


def retrieval_tokens(query: str) -> list[str]:
    stop = {
        "что",
        "как",
        "для",
        "или",
        "это",
        "мне",
        "меня",
        "about",
        "with",
        "from",
        "the",
        "and",
        "you",
        "your",
    }
    tokens = []
    for token in re.findall(r"[a-zа-я0-9-]{3,}", query.lower()):
        if token not in stop:
            tokens.append(token)
    return list(dict.fromkeys(tokens))[:24]


def retrieval_score(text: str, path: Path, tokens: list[str], age_query: bool) -> int:
    haystack = text.lower()
    rel = path.as_posix().lower()
    score = 0
    for token in tokens:
        count = haystack.count(token)
        if count:
            score += min(count, 8)
        if token in rel:
            score += 3
    if age_query and re.search(r"\b\d{1,2}\s*(?:год|года|лет|year|years|year-old)", haystack):
        score += 18
    if path.name in {"profile.md", "durable_facts.md", "personal_model.md", "answer_preferences.md"}:
        score += 8
    return score


def retrieval_snippet(text: str, tokens: list[str], age_query: bool, *, max_chars: int) -> str:
    lines = text.splitlines()
    wanted: list[int] = []
    for index, line in enumerate(lines):
        lower = line.lower()
        if any(token in lower for token in tokens) or (
            age_query and re.search(r"\b\d{1,2}\s*(?:год|года|лет|year|years|year-old)", lower)
        ):
            wanted.extend(range(max(0, index - 1), min(len(lines), index + 2)))
    if not wanted:
        return text[:max_chars].strip()
    selected_lines = []
    seen: set[int] = set()
    for index in wanted:
        if index in seen:
            continue
        seen.add(index)
        selected_lines.append(lines[index])
        if sum(len(line) for line in selected_lines) > max_chars:
            break
    snippet = "\n".join(selected_lines).strip()
    return snippet[:max_chars].rstrip() + ("\n...[truncated]" if len(snippet) > max_chars else "")


def project_context_score(path: Path, query: str) -> int:
    rel = path.as_posix().lower()
    score = 0
    if path.name in {"life-os.md", "research-positioning-2026.md", "masters-applications-2026.md", "ai-economics.md"}:
        score += 20
    if path.name == "_index.md":
        score += 8
    if path.name in {"questions.md", "decisions.md", "progress.md"}:
        score += 4
    for token in re.findall(r"[a-zа-я0-9-]{4,}", query):
        if token in rel:
            score += 5
    return score


def render_wiki_page_context(root: Path, page_id: str) -> str:
    try:
        state = load_pilot_state(root)
    except Exception:
        return "_unavailable_"
    page = next((item for item in state.get("wikiPages") or [] if item.get("id") == page_id), None)
    if not isinstance(page, dict):
        return f"Page id: {page_id or '_empty_'}"
    rows = [
        f"Page id: {page_id}",
        f"Title: {clean_text(page.get('title'), '')}",
        f"Status: {clean_text(page.get('status'), '')}",
    ]
    source_path = clean_text(page.get("sourcePath"), "")
    if source_path:
        rows.append(f"Source path: {source_path}")
        source_text = read_context_file(root, source_path, max_chars=2400)
        if source_text:
            rows.extend(["", source_text])
    elif page.get("body"):
        rows.extend(["", clean_text(page.get("body"), "")[:2400]])
    return "\n".join(rows)


def ticket_from_plane(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    item = payload.get("plane_work_item") or payload.get("work_item") or payload.get("issue") or payload
    if not isinstance(item, dict):
        raise ValueError("plane_work_item must be an object")
    title = clean_text(item.get("name") or item.get("title"), "Untitled Plane work item")
    plane_id = clean_text(item.get("id") or item.get("external_id"), slugify(title, "plane-item"))
    description = html_to_text(str(item.get("description_html") or item.get("description") or ""))
    priority = clean_text(item.get("priority"), "medium").lower()
    provider = resolve_provider({"provider": payload.get("provider") or item.get("provider") or "codex_cli"})
    ticket_payload = {
        "id": safe_id(f"life_os_plane_{plane_id}"),
        "title": title,
        "plane_id": plane_id,
        "description": description,
        "priority": priority,
        "provider": provider,
        "repo_id": clean_text(payload.get("repo_id"), "life_os"),
        "extra_instructions": clean_text(payload.get("extra_instructions"), ""),
    }
    result: dict[str, Any] = {
        "dry_run": not bool(payload.get("create")),
        "ticket_payload": ticket_payload,
    }
    if not payload.get("create"):
        return result
    ticket_path = create_ticket(root, ticket_payload)
    result["dry_run"] = False
    result["ticket"] = {
        "id": ticket_payload["id"],
        "path": root_rel(root, ticket_path),
        "title": title,
    }
    return result


def run_preview(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    request = build_run_request(root, payload)
    return {
        "dry_run": True,
        "run_request": request,
        "prompt_packet": request["prompt_packet"],
        "prompt": request["prompt_packet"]["prompt"],
        "command": request["command_preview"]["command"],
    }


def run_handoff(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    request = build_run_request(root, payload)
    project = "life_os"
    run_dir = root / "projects/life-os/runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = unique_path(run_dir / f"{utc_stamp()}-{slugify(str(request['ticket_path']), 'ticket')}-handoff.md")
    handoff_path.write_text(render_handoff(request, include_prompt=bool(payload.get("include_prompt"))), encoding="utf-8")
    return {
        "schema_version": "run-handoff/v1",
        "dry_run": True,
        "id": safe_id(f"{request['run_id']}_handoff"),
        "run_id": request["run_id"],
        "handoff_path": root_rel(root, handoff_path),
        "ticket_path": request["ticket_path"],
        "project": project,
        "provider": request["provider"],
        "repo_id": request["repo_id"],
        "repo_path": request["repo_path"],
        "workspace_path": request["workspace_path"],
        "sandbox": request["sandbox"],
        "validation": request["prompt_packet"]["validation"],
        "writeback": request["writeback"],
        "command_preview": request["command_preview"],
        "command": request["command_preview"]["command"],
        "prompt_chars": len(request["prompt_packet"]["prompt"]),
        "prompt": request["prompt_packet"]["prompt"] if payload.get("include_prompt") else "",
    }


def ask_record(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    provider = resolve_provider(payload)
    repo = resolve_repo(root, clean_text(payload.get("repo_id"), "life_os"), provider)
    record_title = clean_text(payload.get("record_title"), "Plane item")
    question = clean_text(payload.get("question") or payload.get("record_markdown"), "")
    run_id = safe_id(f"life_os_{today()}_{provider}_ask_{int(time.time())}")
    response = "\n".join(
        [
            f"Agent: `{provider}`",
            f"Surface: `{clean_text(payload.get('record_type'), 'plane_record')}`",
            f"Record: {record_title}",
            "",
            "What I would inspect next:",
            "- Plane work item title and description.",
            "- Linked wiki/page context, if present.",
            "- Relevant Life OS skills and repo instructions.",
            "",
            "Current answer:",
            question[:1200] or "No question text was provided.",
            "",
            "Execution note: this local endpoint prepared a provider-neutral answer packet; full command execution stays behind RunRequest.",
        ]
    )
    run_dir = root / "projects/life-os/runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    run_path = unique_path(run_dir / f"{utc_stamp()}-{slugify(record_title, 'ask-record')}-ask.md")
    run_path.write_text(render_ask_result(run_id, provider, repo["id"], response), encoding="utf-8")
    return {
        "ok": True,
        "provider": provider,
        "repo_id": repo["id"],
        "id": run_id,
        "answer": response,
        "run_path": root_rel(root, run_path),
        "patch_path": "",
        "duration_seconds": 0.0,
        "events": [
            {"event": "status", "phase": "completed", "label": "completed", "message": "Prepared local agent answer."}
        ],
    }


def build_run_request(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    ticket_path = safe_markdown_path(root, clean_text(payload.get("path") or payload.get("ticket_path"), ""))
    ticket_text = ticket_path.read_text(encoding="utf-8")
    provider = resolve_provider(payload)
    repo = resolve_repo(root, clean_text(payload.get("repo_id"), "life_os"), provider)
    sandbox = clean_text(payload.get("sandbox"), repo.get("default_sandbox") or "workspace-write")
    if sandbox not in {"read-only", "workspace-write"}:
        raise ValueError(f"Unsupported sandbox: {sandbox}")
    run_id = safe_id(clean_text(payload.get("run_id"), f"life_os_{today()}_{provider}_handoff_{ticket_path.stem}_{int(time.time())}"))
    workspace_path = f"/private/tmp/life-os-agent-runs/{run_id}/repo"
    preview = preview_provider(provider, root, root_rel(root, ticket_path))
    command = " ".join(preview.command_preview)
    packet = build_prompt_packet(ticket_path, ticket_text, provider, repo["id"], workspace_path, sandbox, clean_text(payload.get("extra_instructions"), ""))
    return {
        "schema_version": "run-request/v1",
        "run_id": run_id,
        "ticket_path": root_rel(root, ticket_path),
        "project": "life_os",
        "repo_id": repo["id"],
        "repo_path": repo["path"],
        "provider": provider,
        "provider_implemented": provider == "codex_cli",
        "execution_mode": clean_text(payload.get("execution_mode"), "isolated"),
        "workspace_path": workspace_path,
        "sandbox": sandbox,
        "dry_run": True,
        "prompt_packet": packet,
        "command_preview": {
            "implemented": provider == "codex_cli",
            "command": command,
            "notes": "Provider-neutral Life OS handoff. UI never runs shell directly.",
        },
        "writeback": {
            "run_log_dir": "projects/life-os/runs",
            "ticket_path": root_rel(root, ticket_path),
        },
    }


def find_pilot_work_item(
    root: Path,
    issue_id: str,
    *,
    scope: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    state = load_pilot_state(root, scope=scope)
    resolved_issue_id = resolve_pilot_issue_id(root, issue_id, scope=scope, project_id=project_id)
    matches = [
        item
        for item in state.get("workItems") or []
        if isinstance(item, dict)
        and item.get("id") == resolved_issue_id
        and (not project_id or (item.get("projectId") or item.get("project_id") or PROJECT_ID) == project_id)
    ]
    if not matches:
        raise ValueError(f"Unknown issue_id `{issue_id}`")
    if len(matches) > 1 and not project_id:
        raise ValueError(f"Ambiguous issue_id `{issue_id}`; project_id is required")
    return matches[0]


def resolve_pilot_issue_id(
    root: Path,
    issue_id: str,
    *,
    scope: str | None = None,
    project_id: str | None = None,
) -> str:
    """Resolve Plane display ids like KAVALERS-3 to the stored work item id.

    The local Plane adapter renders dynamic project issues as
    <project identifier>-<sequence>, while the Markdown-backed store keeps the
    durable id as LIFE-<sequence>. Agent APIs must accept both forms.
    """

    requested = clean_text(issue_id, "")
    if not requested:
        return ""
    state = load_pilot_state(root, scope=scope)
    for item in state.get("workItems") or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        item_project_id = str(item.get("projectId") or item.get("project_id") or PROJECT_ID)
        if item_id == requested and (not project_id or item_project_id == project_id):
            return item_id

    display_match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)-(\d+)", requested)
    if not display_match:
        return requested
    project_identifier, sequence = display_match.groups()
    candidate_project_ids = pilot_project_ids_for_identifier(state, project_identifier)
    if project_id:
        candidate_project_ids = [value for value in candidate_project_ids if value == project_id]
    if not candidate_project_ids:
        return requested
    for item in state.get("workItems") or []:
        if not isinstance(item, dict):
            continue
        item_project_id = str(item.get("projectId") or item.get("project_id") or PROJECT_ID)
        if item_project_id not in candidate_project_ids:
            continue
        if issue_sequence_from_id(str(item.get("id") or "")) == int(sequence):
            return str(item.get("id") or requested)
    return requested


def pilot_project_ids_for_identifier(state: dict[str, Any], identifier: str) -> list[str]:
    normalized = clean_project_identifier(identifier)
    if not normalized:
        return []
    projects: list[dict[str, Any]] = []
    base_project = state.get("project")
    if isinstance(base_project, dict):
        projects.append(base_project)
    projects.extend(item for item in state.get("createdProjects") or [] if isinstance(item, dict))
    ids: list[str] = []
    for project in projects:
        if clean_project_identifier(str(project.get("identifier") or "")) == normalized:
            project_id = str(project.get("id") or "").strip()
            if project_id and project_id not in ids:
                ids.append(project_id)
    return ids


def clean_project_identifier(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "", str(value or "").strip().upper())
    return cleaned[:32]


def issue_sequence_from_id(value: str) -> int:
    match = re.search(r"(\d+)$", value)
    return int(match.group(1)) if match else 0


def normalize_sandbox(value: str) -> str:
    sandbox = value or "workspace-write"
    if sandbox not in {"read-only", "workspace-write"}:
        raise ValueError(f"Unsupported sandbox: {sandbox}")
    return sandbox


def infer_preflight_questions(title: str, description: str, acceptance: str) -> list[str]:
    questions: list[str] = []
    if not description:
        questions.append("The work item has no description; confirm the expected outcome before broad edits.")
    if not acceptance:
        questions.append("Acceptance criteria are empty; the agent will infer minimal validation unless you add criteria.")
    if len(title) < 8:
        questions.append("The title is short; confirm that the task scope is intentional.")
    return questions[:3]


def infer_preflight_risks(provider: str, sandbox: str, context: Any) -> list[str]:
    risks: list[str] = []
    if provider != "codex_cli":
        risks.append("Headless execution is currently implemented only for Codex; this provider should use handoff mode.")
    if sandbox == "workspace-write":
        risks.append("Workspace-write can edit files; the result must name changed files and validation.")
    if not context.included:
        risks.append("Context preview is empty; the agent may need a narrower context query or manual context.")
    return risks[:4]


def render_issue_agent_source_prompt(issue_id: str, title: str, description: str, acceptance: str, context_query: str) -> str:
    return "\n".join(
        [
            f"Work item `{issue_id}`: {title}",
            "",
            "Description:",
            description or "_empty_",
            "",
            "Acceptance:",
            acceptance or "_empty_",
            "",
            "Context query:",
            context_query or "_empty_",
        ]
    )


def render_preflight_comment_html(run: dict[str, Any], plan: dict[str, Any]) -> str:
    skills = list(plan.get("skills") or [])
    skill_names = [str(skill.get("id") or skill.get("name") or "") for skill in skills if isinstance(skill, dict)]
    included = list(plan.get("includedContext") or [])
    project_files = [str(item) for item in list(plan.get("projectContextFiles") or []) if str(item).strip()]
    questions = [str(item) for item in list(plan.get("questions") or []) if str(item).strip()]
    risks = [str(item) for item in list(plan.get("risks") or []) if str(item).strip()]
    lines = [
        "<p><strong>Life OS Agent preflight</strong></p>",
        f"<p>Run: <code>{html.escape(str(run.get('id') or ''))}</code>. "
        f"Provider: <code>{html.escape(str(plan.get('provider') or ''))}</code>. "
        f"Sandbox: <code>{html.escape(str(plan.get('sandbox') or ''))}</code>.</p>",
        "<p>I will not start execution until you click <strong>Run Codex</strong> on this message or in the Agent panel.</p>",
        f"<p>Web research: <code>{html.escape(str(plan.get('webResearchPolicy') or 'model_decides'))}</code>.</p>",
        "<p><strong>Planned skills</strong></p>",
        html_list(skill_names or ["_none_"]),
        "<p><strong>Context preview</strong></p>",
        html_list([str(item.get("new_path") or item.get("old_path") or item) for item in included[:5] if isinstance(item, dict)] or ["_empty_"]),
        "<p><strong>Project files</strong></p>",
        html_list(project_files or ["_empty_"]),
    ]
    if questions:
        lines.extend(["<p><strong>Open questions</strong></p>", html_list(questions)])
    if risks:
        lines.extend(["<p><strong>Risks</strong></p>", html_list(risks)])
    return "".join(lines)


def html_list(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in items if item) + "</ul>"


def build_prompt_packet(
    ticket_path: Path,
    ticket_text: str,
    provider: str,
    repo_id: str,
    workspace_path: str,
    sandbox: str,
    extra_instructions: str,
) -> dict[str, Any]:
    title = markdown_title(ticket_text, ticket_path.stem.replace("-", " ").title())
    skills = infer_relevant_skills(ticket_text, extra_instructions)
    prompt = "\n".join(
        [
            "Use Life OS. Mode: provider-neutral bounded task execution.",
            "",
            "## Plane Work Item Handoff",
            "",
            f"- Ticket path: `{ticket_path.as_posix()}`",
            f"- Title: {title}",
            f"- Provider: `{provider}`",
            f"- Repo id: `{repo_id}`",
            f"- Execution workspace: `{workspace_path}`",
            f"- Sandbox: `{sandbox}`",
            "",
            "## Execution Rules",
            "",
            "- Read AGENTS.md and relevant local skills first.",
            "- Stay inside the repo whitelist and the requested sandbox.",
            "- Do not touch secrets or unrelated files.",
            "- Write a clear result, validation, changed files, blockers, and follow-ups.",
            "",
            "## Relevant Skills",
            "",
            *[f"- {skill}" for skill in skills],
            "",
            "## Extra Instructions",
            "",
            extra_instructions or "_none_",
            "",
            "## Source Ticket Markdown",
            "",
            "```markdown",
            ticket_text.strip(),
            "```",
        ]
    )
    return {
        "schema_version": "prompt-packet/v1",
        "packet_id": safe_id(f"packet_{ticket_path.stem}_{provider}"),
        "ticket_id": safe_id(ticket_path.stem),
        "ticket_path": ticket_path.as_posix(),
        "project_id": "life_os",
        "repo_id": repo_id,
        "objective": title,
        "context_files": [],
        "source_refs": [],
        "response_mode_id": "operator_brief",
        "response_mode_instructions": "Be concrete, brief, and evidence-oriented.",
        "skills": skills,
        "resolved_skills": [resolved_skill(skill) for skill in skills],
        "constraints": ["repo whitelist", "no browser shell execution", "no secrets"],
        "forbidden_actions": ["arbitrary path execution", "secret storage", "unrelated refactors"],
        "acceptance_checks": ["result or blocker is written back to Plane/Life OS"],
        "validation": "Run the smallest relevant local validation and report exact output.",
        "expected_output_schema": None,
        "original_ticket_markdown": ticket_text,
        "prompt": prompt,
    }


def infer_relevant_skills(*texts: str) -> list[str]:
    haystack = "\n".join(texts).lower()
    product_task = any(keyword in haystack for keyword in PRODUCT_KEYWORDS)
    research_task = any(keyword in haystack for keyword in RESEARCH_KEYWORDS)
    feedback_task = any(keyword in haystack for keyword in FEEDBACK_LEARNING_KEYWORDS)
    implementation_task = any(keyword in haystack for keyword in IMPLEMENTATION_KEYWORDS)
    career_task = any(keyword in haystack for keyword in CAREER_ADMISSIONS_KEYWORDS)
    personal_task = any(keyword in haystack for keyword in PERSONAL_OS_KEYWORDS)
    architecture_task = any(keyword in haystack for keyword in ARCHITECTURE_KEYWORDS)
    if any(keyword in haystack for keyword in NO_CODE_EXECUTION_KEYWORDS):
        implementation_task = False

    skills: list[str] = []
    if product_task or research_task or career_task or personal_task:
        skills.append("answer-harness")
    if feedback_task:
        skills.extend(FEEDBACK_LEARNING_SKILLS)
    if personal_task:
        skills.append("personal-operating-system")
    if career_task:
        skills.extend(["career-risk-strategy", "academic-cv-admissions"])
    if product_task:
        skills.extend(PRODUCT_VALIDATION_SKILLS)
    if research_task:
        skills.extend(RESEARCH_SKILLS)
    if architecture_task:
        skills.extend(["architecture-boundary-review", "coding-security-sanity"])
    if implementation_task and not (product_task or research_task or feedback_task):
        skills.extend(DEFAULT_SKILLS)
    if implementation_task and feedback_task:
        skills.extend(["coding-provider-adapter", "coding-test-first"])
    if implementation_task and product_task and ("ui" in haystack or "ux" in haystack or "frontend" in haystack):
        skills.extend(["frontend-implementation-qa", "coding-feature-implementation", "coding-test-first"])
    if not skills:
        skills.extend(["codex-project-governance", "coding-repo-onboarding"])
    return list(dict.fromkeys(skills))


def resolved_skill(skill: str) -> dict[str, str]:
    return {
        "id": skill,
        "name": skill,
        "prompt_summary": "",
        "local_path": f".agents/skills/{skill}/SKILL.md",
    }


def resolve_provider(payload: dict[str, Any]) -> str:
    return normalize_provider(str(payload.get("provider") or "codex_cli"))


def resolve_repo(root: Path, repo_id: str, provider: str) -> dict[str, str]:
    repos = load_repos(root)
    if repo_id not in repos:
        raise ValueError(f"Unknown repo_id `{repo_id}`")
    repo = repos[repo_id]
    providers = [str(item) for item in repo.get("providers", [])]
    if provider not in providers:
        raise ValueError(f"Provider `{provider}` is not allowed for repo `{repo_id}`")
    repo_path = Path(str(repo.get("path") or root)).expanduser()
    return {"id": repo_id, "path": str(repo_path), "default_sandbox": str(repo.get("default_sandbox") or "workspace-write")}


def load_repos(root: Path) -> dict[str, dict[str, Any]]:
    path = root / AGENT_SYSTEM_REPOS
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        repos = data.get("repos")
        if isinstance(repos, dict) and repos:
            return repos
    return {
        "life_os": {
            "path": str(root),
            "providers": ["codex_cli", "claude_code"],
            "default_sandbox": "workspace-write",
        }
    }


def create_ticket(root: Path, ticket: dict[str, str]) -> Path:
    ticket_dir = root / "projects/life-os/tickets"
    ticket_dir.mkdir(parents=True, exist_ok=True)
    path = unique_path(ticket_dir / f"{today()}-{slugify(ticket['title'], 'plane-item')}.md")
    body = render_ticket(ticket)
    check_safe_content(body)
    path.write_text(body, encoding="utf-8")
    return path


def render_ticket(ticket: dict[str, str]) -> str:
    title = ticket["title"]
    return f"""---
id: {ticket["id"]}
type: task
status: active
privacy: sensitive
updated: {today()}
role: codex_ticket
project: life_os
task_status: todo
execution_provider: {ticket["provider"]}
repo_id: {ticket["repo_id"]}
---

# {title}

## Goal

Handle the Plane work item as a bounded Life OS agent task.

## Context

- Plane item id: `{ticket["plane_id"]}`
- Priority: `{ticket["priority"]}`

## Plane Description

{ticket["description"] or "_No Plane description was provided._"}

## Acceptance Criteria

- [ ] Agent output is reviewable in Plane comments or Life OS run logs.
- [ ] The result names validation performed or the blocker.

## Validation

```bash
python3 scripts/validate_brain.py
```

## Extra Instructions

{ticket["extra_instructions"] or "_none_"}
"""


def render_handoff(request: dict[str, Any], include_prompt: bool) -> str:
    prompt = request["prompt_packet"]["prompt"]
    prompt_block = f"\n## Prompt\n\n```markdown\n{prompt}\n```\n" if include_prompt else ""
    return f"""---
id: {safe_id(str(request["run_id"]) + "_handoff")}
type: task
status: active
privacy: sensitive
updated: {today()}
role: run_handoff
run_id: {request["run_id"]}
ticket_path: {request["ticket_path"]}
execution_provider: {request["provider"]}
repo_id: {request["repo_id"]}
---

# Agent Handoff: {request["ticket_path"]}

- Provider: `{request["provider"]}`
- Repo id: `{request["repo_id"]}`
- Sandbox: `{request["sandbox"]}`
- Workspace: `{request["workspace_path"]}`
- Command preview: `{request["command_preview"]["command"]}`

## Validation

{request["prompt_packet"]["validation"]}
{prompt_block}
"""


def render_ask_result(run_id: str, provider: str, repo_id: str, answer: str) -> str:
    return f"""---
id: {run_id}
type: answer
status: active
privacy: sensitive
updated: {today()}
role: run_result
execution_provider: {provider}
repo_id: {repo_id}
---

# Agent Answer

{answer}
"""


def agent_draft_response(
    root: Path,
    provider: str,
    surface: str,
    task: str,
    context: str,
    *,
    user_prompt: str = "",
    internal_context: str = "",
    execute: bool = False,
    allow_fallback: bool = True,
) -> dict[str, str]:
    prompt = build_ai_prompt(surface, task, context, user_prompt=user_prompt, internal_context=internal_context)
    fallback = fallback_agent_response(surface, task, context, user_prompt=user_prompt)
    if not execute:
        if not allow_fallback:
            error = "Provider execution was not requested. Wiki AI answers require a real provider run."
            return {
                "response": provider_error_response(provider, error),
                "execution": "not_executed",
                "run_path": "",
                "log_path": "",
                "execution_error": error,
            }
        return {"response": fallback, "execution": "fallback", "run_path": "", "log_path": "", "execution_error": ""}
    if provider != "codex_cli":
        if not allow_fallback:
            error = f"Provider `{provider}` is not executable for inline AI yet."
            return {
                "response": provider_error_response(provider, error),
                "execution": "not_executed",
                "run_path": "",
                "log_path": "",
                "execution_error": error,
            }
        return {
            "response": fallback,
            "execution": "fallback",
            "run_path": "",
            "log_path": "",
            "execution_error": f"Provider `{provider}` is not executable for inline AI yet.",
        }
    try:
        result = run_codex_cli_prompt(root, surface, prompt)
        response = result["response"].strip() or fallback
        return {
            "response": response,
            "execution": "codex_cli",
            "run_path": result["run_path"],
            "log_path": result.get("log_path", ""),
            "execution_error": "",
        }
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if not allow_fallback:
            error = str(exc)
            return {
                "response": provider_error_response(provider, error),
                "execution": "error",
                "run_path": "",
                "log_path": "",
                "execution_error": error,
            }
        return {
            "response": fallback,
            "execution": "fallback",
            "run_path": "",
            "log_path": "",
            "execution_error": str(exc),
        }


def should_execute_codex(payload: dict[str, Any]) -> bool:
    if "execute_provider" in payload:
        return bool(payload.get("execute_provider"))
    if "use_codex_cli" in payload:
        return bool(payload.get("use_codex_cli"))
    return env_flag("LIFE_OS_ENABLE_CODEX_CLI")


def env_flag(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def build_ai_prompt(surface: str, task: str, context: str, *, user_prompt: str = "", internal_context: str = "") -> str:
    common = [
        "You are Life OS Agent inside Plane UI.",
        "Return only pasteable content for the Plane editor. No preface, no code fences.",
        "Use the user's language. If the input is Russian, answer in Russian.",
        "Do not give generic advice like 'clarify the expected result' unless it is placed under concrete open questions.",
        "Do not invent local file paths or claim you executed tools.",
    ]
    if surface == "wiki_selection":
        return "\n".join(
            [
                *common,
                "",
                "Surface: Life OS AI chat inside a Plane wiki page.",
                "Primary task: answer the latest user question. The selected text is context, not the task, unless the question explicitly asks to edit it.",
                "Use the ContextPacket below: profile, answer contract, personal model, project map, current page, selected text, and thread history.",
                "If the user asks about Alex, use profile.md and notes/user/*.md directly. If context conflicts, say which file says what.",
                "If the user asks about projects, use the project map from projects/*.md and project indexes.",
                "Do not answer with a generic checklist. Do not say only 'clarify the expected result' unless the answer genuinely cannot proceed.",
                "Expected shape:",
                "- reconstruct the real question in one compact sentence;",
                "- give a direct useful answer first;",
                "- name the local context files used when relevant;",
                "- add concrete next step or uncertainty only if it changes the answer;",
                "- if external/current facts are needed and not available, say so instead of fabricating sources.",
                "",
                "ContextPacket:",
                internal_context or "_none_",
                "",
                f"Latest user question: {user_prompt or task}",
                "",
                "Selected text from wiki:",
                context[:6000] or "_empty_",
            ]
        )
    if is_text_rewrite_task(task, context):
        return "\n".join(
            [
                *common,
                "",
                "Surface: Plane work item text rewriting assistant.",
                "Task: rewrite or complete the user's rough text into useful pasteable text for the Plane editor.",
                "Use the Relevant skills in Agent context as operating instructions.",
                "Rewrite/editing mode: return the improved text first. Do not replace it with a planning checklist.",
                "If the user provided only a request and no actual draft, write a concise task brief that says what text should be written and what is missing.",
                "Expected shape:",
                "## Текст",
                "## Что уточнить",
                "",
                "Agent context:",
                internal_context or "_none_",
                "",
                f"Plane task instruction: {task}",
                "",
                "User title, rough idea, or current description:",
                context[:4000] or "_empty_",
            ]
        )
    return "\n".join(
        [
            *common,
            "",
            "Surface: Plane work item text structuring assistant.",
            "Task: structure the user's title, rough note, or current description into a clear Plane work item.",
            "Do not force software fields. If the item is research, personal, product, or life planning, structure it as that kind of task.",
            "Do not mention that this is a draft from a short Plane item.",
            "Keep the result specific to the user's wording; do not return a generic task template.",
            "Use the Relevant skills in Agent context as operating instructions.",
            "Expected shape:",
            "## Цель / Goal",
            "## Контекст / Context",
            "## План проверки / Check Plan",
            "## Критерии готовности / Done Criteria",
            "## Вопросы / Questions",
            "",
            "Agent context:",
            internal_context or "_none_",
            "",
            f"Plane task instruction: {task}",
            "",
            "User title, rough idea, or current description:",
            context[:4000] or "_empty_",
        ]
    )


def fallback_agent_response(surface: str, task: str, context: str, *, user_prompt: str = "") -> str:
    source = context.strip() or task.strip() or "Untitled"
    if surface == "wiki_selection":
        instruction = user_prompt.strip() or task.strip() or "помоги с выделенным фрагментом"
        return "\n".join(
            [
                "## Ответ",
                "",
                f"По выделенному фрагменту: {source[:500]}",
                "",
                f"Запрос: {instruction}",
                "",
                "## Что сделать дальше",
                "",
                "- Уточнить, нужен ли короткий ответ, редактура текста, поиск источников или превращение фрагмента в задачу.",
                "- Если нужен поиск литературы, сформулировать 2-3 ключевых термина и критерии качества источников.",
                "- Если это черновик wiki, добавить результат прямо под выделенным фрагментом и сохранить исходную мысль.",
            ]
        )
    return structured_work_item_response(task, source)


def structured_work_item_response(task: str, source: str) -> str:
    text = clean_text(source, "").strip() or clean_text(task, "").strip() or "Untitled"
    if has_cyrillic(f"{task}\n{text}"):
        return structured_work_item_response_ru(task, text)
    return structured_work_item_response_en(task, text)


def structured_work_item_response_ru(task: str, text: str) -> str:
    lower = text.lower()
    if is_text_rewrite_task(task, text):
        return rewrite_text_fallback_ru(text)
    goal = f"Ответить на вопрос: {text}" if text.endswith("?") else f"Разобраться с задачей: {text}."
    context_lines = [f"- Исходная формулировка: {text}"]
    check_plan = [
        "- Разложить запрос на 2-4 проверяемых подзадачи.",
        "- Собрать факты, ограничения и варианты решения.",
        "- Сравнить варианты по понятным критериям и дать короткую рекомендацию.",
    ]
    done = [
        "- Есть конкретный ответ или план, а не общий список советов.",
        "- Понятно, какие критерии использовались для выбора.",
        "- Выписаны риски, ограничения и следующий шаг.",
    ]
    questions = [
        "- Какой формат результата нужен: короткий ответ, исследование, план действий или wiki-заметка?",
        "- Какие ограничения по срокам, бюджету, географии или источникам важны?",
    ]

    if any(token in lower for token in ("купить", "покуп", "выбрать", "завести")):
        check_plan = [
            "- Определить бюджет, город/страну, сроки и обязательные требования.",
            "- Найти надежные варианты и признаки недобросовестных продавцов.",
            "- Сравнить варианты по здоровью/качеству, документам, цене и рискам.",
            "- Сформулировать короткий чеклист перед покупкой.",
        ]
        done = [
            "- Есть список критериев выбора и красных флагов.",
            "- Понятно, где искать надежные варианты и какие документы проверить.",
            "- Есть следующий практический шаг.",
        ]
        questions = [
            "- В каком городе или стране искать?",
            "- Какой бюджет и срок покупки?",
            "- Нужен быстрый обзор, глубокое исследование или готовый чеклист?",
        ]

    is_competitor_task = any(token in lower for token in ("конкурент", "рынок", "market", "competitor", "аналог"))
    if is_competitor_task:
        check_plan = [
            "- Зафиксировать сегмент рынка и типы конкурентов.",
            "- Собрать прямые конкуренты, косвенные альтернативы и open-source аналоги.",
            "- Сравнить их по целевой аудитории, сильным сторонам, слабым местам и цене.",
            "- Выделить, где у нашего продукта может быть отличие.",
        ]
        done = [
            "- Есть таблица или список конкурентов с критериями сравнения.",
            "- Отдельно отмечены прямые и косвенные альтернативы.",
            "- Есть вывод: что копировать, чего избегать, где возможна ниша.",
        ]
        questions = [
            "- Какой рынок сравниваем: project management, wiki, agent control plane или second brain?",
            "- Нужны только open-source решения или коммерческие тоже?",
            "- Нас интересует быстрый обзор или полноценное исследование с источниками?",
        ]

    if not is_competitor_task and any(token in lower for token in ("исслед", "найди", "литератур", "paper", "source", "источник")):
        check_plan = [
            "- Сформулировать поисковые запросы и критерии качества источников.",
            "- Найти первичные источники, обзоры и сильные практические материалы.",
            "- Разделить факты, интерпретации и спорные места.",
            "- Вернуть краткий вывод с ссылками и степенью уверенности.",
        ]
        done = [
            "- Есть список источников и краткое объяснение, почему они релевантны.",
            "- Вывод не смешивает факты и догадки.",
            "- Понятно, что проверить дальше.",
        ]
        questions = [
            "- Нужны академические статьи, продуктовые источники или оба типа?",
            "- Какая глубина нужна: быстрый ответ, 30-60 минут исследования или глубокий обзор?",
            "- На каком языке и в каком формате вернуть результат?",
        ]

    return "\n".join(
        [
            "## Цель",
            "",
            goal,
            "",
            "## Контекст",
            "",
            *context_lines,
            "",
            "## План проверки",
            "",
            *check_plan,
            "",
            "## Критерии готовности",
            "",
            *done,
            "",
            "## Вопросы",
            "",
            *questions,
        ]
    )


def structured_work_item_response_en(task: str, text: str) -> str:
    if is_text_rewrite_task(task, text):
        return rewrite_text_fallback_en(text)
    goal = f"Answer this question: {text}" if text.endswith("?") else f"Clarify and complete this task: {text}."
    return "\n".join(
        [
            "## Goal",
            "",
            goal,
            "",
            "## Context",
            "",
            f"- Source text: {text}",
            "",
            "## Check Plan",
            "",
            "- Break the request into concrete sub-questions.",
            "- Gather the relevant constraints, facts, and options.",
            "- Compare the options and return a concise recommendation.",
            "",
            "## Done Criteria",
            "",
            "- The result is concrete enough to discuss or execute.",
            "- Criteria, risks, and next steps are explicit.",
            "",
            "## Questions",
            "",
            "- Should this be a quick answer, a deeper research pass, or an agent task?",
            "- Are there constraints on time, budget, geography, sources, or output format?",
        ]
    )


def is_text_rewrite_task(task: str, text: str) -> bool:
    haystack = f"{task}\n{text}".lower()
    return any(token in haystack for token in TEXT_REWRITE_KEYWORDS)


def rewrite_text_fallback_ru(text: str) -> str:
    source = clean_text(text, "").strip()
    return "\n".join(
        [
            "## Текст",
            "",
            "Нужно переписать черновик в полноценный связный текст: убрать черновые формулировки, сохранить исходный смысл и довести результат до варианта, который можно сразу обсуждать или вставлять в задачу.",
            "",
            "Исходный драфт:",
            "",
            source or "_пусто_",
            "",
            "## Что уточнить",
            "",
            "- Для кого пишем текст и где он будет использоваться?",
            "- Нужен деловой, простой, академический или продуктовый тон?",
        ]
    )


def rewrite_text_fallback_en(text: str) -> str:
    source = clean_text(text, "").strip()
    return "\n".join(
        [
            "## Text",
            "",
            "Rewrite the draft into a complete, coherent text while preserving the original intent and removing placeholder wording.",
            "",
            "Source draft:",
            "",
            source or "_empty_",
            "",
            "## Questions",
            "",
            "- Who is the text for, and where will it be used?",
            "- Should the tone be practical, formal, academic, or product-focused?",
        ]
    )


def has_cyrillic(value: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", value))


def provider_error_response(provider: str, error: str) -> str:
    return "\n".join(
        [
            "## AI не ответил",
            "",
            f"Provider: `{provider}`",
            "",
            f"Ошибка: {error}",
            "",
            "Это не содержательный ответ модели. Нужно перезапустить запрос после восстановления provider-а или выбрать другой provider.",
        ]
    )


class AgentRunCanceled(Exception):
    """Raised when a user cancels a running provider process from Plane."""


def run_codex_cli_prompt(
    root: Path,
    surface: str,
    prompt: str,
    *,
    sandbox: str = "read-only",
    cancel_check: Callable[[], bool] | None = None,
    force_local: bool = False,
    timeout_seconds: int | str | None = None,
    event_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, str]:
    if not force_local:
        runner_url = provider_runner_url()
        if runner_url:
            return run_codex_cli_prompt_via_runner(root, surface, prompt, sandbox=sandbox, runner_url=runner_url)
    exe = shutil.which("codex")
    if not exe:
        raise ValueError("Codex CLI is not installed or not on PATH.")
    sandbox = normalize_sandbox(sandbox)
    timeout = codex_timeout_seconds(timeout_seconds)
    run_dir = root / "projects/life-os/runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    output_path = unique_path(run_dir / f"{utc_stamp()}-{slugify(surface, 'ai')}-codex-response.md")
    transcript_path = output_path.with_suffix(".transcript.txt")
    command = [
        exe,
        "exec",
        "--sandbox",
        sandbox,
        "--cd",
        str(root),
        "--output-last-message",
        str(output_path),
    ]
    if event_callback is not None:
        command.append("--json")
    command.append("-")
    if event_callback is not None:
        return run_codex_cli_prompt_streaming(
            root,
            command,
            prompt,
            output_path,
            transcript_path,
            timeout=timeout,
            event_callback=event_callback,
        )
    if cancel_check is not None:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(root),
            text=True,
        )
        deadline = time.monotonic() + timeout
        input_text: str | None = prompt
        while True:
            try:
                stdout, stderr = process.communicate(input=input_text, timeout=1)
                break
            except subprocess.TimeoutExpired:
                input_text = None
                if cancel_check():
                    process.kill()
                    stdout, stderr = process.communicate(timeout=5)
                    write_codex_transcript(transcript_path, command, process.returncode, stdout, stderr, timeout=timeout)
                    raise AgentRunCanceled(f"Codex CLI run was canceled. Transcript: {root_rel(root, transcript_path)}")
                if time.monotonic() > deadline:
                    process.kill()
                    stdout, stderr = process.communicate(timeout=5)
                    write_codex_transcript(transcript_path, command, "timeout", stdout, stderr, timeout=timeout)
                    raise ValueError(f"Codex CLI timed out after {timeout} seconds. Transcript: {root_rel(root, transcript_path)}")
        write_codex_transcript(transcript_path, command, process.returncode, stdout, stderr)
        if process.returncode != 0:
            detail = (stderr or stdout or "Codex CLI failed").strip().splitlines()[-5:]
            raise ValueError("Codex CLI failed: " + " ".join(detail))
        response = output_path.read_text(encoding="utf-8") if output_path.exists() else stdout
        if output_path.exists() and not response.startswith("---\n"):
            run_id = safe_id(f"life_os_{today()}_codex_cli_{surface}_{int(time.time())}")
            output_path.write_text(render_ask_result(run_id, "codex_cli", "life_os", response), encoding="utf-8")
        return {"response": response, "run_path": root_rel(root, output_path), "log_path": root_rel(root, transcript_path)}
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            cwd=str(root),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
        write_codex_transcript(transcript_path, command, "timeout", stdout, stderr, timeout=timeout)
        raise ValueError(
            f"Codex CLI timed out after {timeout} seconds. Transcript: {root_rel(root, transcript_path)}"
        ) from exc
    write_codex_transcript(transcript_path, command, completed.returncode, completed.stdout, completed.stderr)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "Codex CLI failed").strip().splitlines()[-5:]
        raise ValueError("Codex CLI failed: " + " ".join(detail))
    response = output_path.read_text(encoding="utf-8") if output_path.exists() else completed.stdout
    if output_path.exists() and not response.startswith("---\n"):
        run_id = safe_id(f"life_os_{today()}_codex_cli_{surface}_{int(time.time())}")
        output_path.write_text(render_ask_result(run_id, "codex_cli", "life_os", response), encoding="utf-8")
    return {"response": response, "run_path": root_rel(root, output_path), "log_path": root_rel(root, transcript_path)}


def run_codex_cli_prompt_streaming(
    root: Path,
    command: list[str],
    prompt: str,
    output_path: Path,
    transcript_path: Path,
    *,
    timeout: int,
    event_callback: Callable[[dict[str, Any]], None],
) -> dict[str, str]:
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(root),
        text=True,
        bufsize=1,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    process.stdin.write(prompt)
    process.stdin.close()
    deadline = time.monotonic() + timeout
    event_callback({"event": "provider_started", "message": "Codex CLI started.", "phase": "provider"})
    while True:
        if time.monotonic() > deadline:
            process.kill()
            stderr_parts.append(process.stderr.read() or "")
            write_codex_transcript(transcript_path, command, "timeout", "".join(stdout_parts), "".join(stderr_parts), timeout=timeout)
            raise ValueError(f"Codex CLI timed out after {timeout} seconds. Transcript: {root_rel(root, transcript_path)}")
        line = process.stdout.readline()
        if line:
            stdout_parts.append(line)
            event_callback(normalize_codex_json_event(line))
            continue
        if process.poll() is not None:
            break
        time.sleep(0.1)
    stderr_parts.append(process.stderr.read() or "")
    returncode = process.wait(timeout=5)
    stdout = "".join(stdout_parts)
    stderr = "".join(stderr_parts)
    write_codex_transcript(transcript_path, command, returncode, stdout, stderr)
    if returncode != 0:
        detail = (stderr or stdout or "Codex CLI failed").strip().splitlines()[-5:]
        raise ValueError("Codex CLI failed: " + " ".join(detail))
    response = output_path.read_text(encoding="utf-8") if output_path.exists() else stdout
    if output_path.exists() and not response.startswith("---\n"):
        run_id = safe_id(f"life_os_{today()}_codex_cli_chat_{int(time.time())}")
        output_path.write_text(render_ask_result(run_id, "codex_cli", "life_os", response), encoding="utf-8")
    event_callback({"event": "provider_completed", "message": "Codex CLI completed.", "phase": "provider"})
    return {"response": response, "run_path": root_rel(root, output_path), "log_path": root_rel(root, transcript_path)}


def normalize_codex_json_event(line: str) -> dict[str, Any]:
    text = line.strip()
    if not text:
        return {"event": "provider_output", "message": "", "phase": "provider"}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {"event": "provider_output", "message": text[:1200], "phase": "provider", "text": text[:4000]}
    event = str(payload.get("type") or payload.get("event") or payload.get("msg") or "codex_event")
    message = (
        payload.get("message")
        or payload.get("text")
        or payload.get("summary")
        or payload.get("delta")
        or payload.get("status")
        or event
    )
    return {
        "event": event,
        "phase": str(payload.get("phase") or event),
        "message": str(message)[:1200],
        "text": text[:4000],
        "raw": payload,
    }


def provider_runner_url() -> str:
    return str(os.environ.get("LIFE_OS_PROVIDER_RUNNER_URL") or "").strip().rstrip("/")


def run_codex_cli_prompt_via_runner(
    root: Path,
    surface: str,
    prompt: str,
    *,
    sandbox: str,
    runner_url: str,
) -> dict[str, str]:
    sandbox = normalize_sandbox(sandbox)
    request = urllib.request.Request(
        f"{runner_url}/v1/codex",
        data=json.dumps(
            {
                "repo_root": provider_runner_repo_root(root),
                "surface": surface,
                "prompt": prompt,
                "sandbox": sandbox,
                "timeout_seconds": codex_timeout_seconds(),
            },
            ensure_ascii=False,
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=codex_timeout_seconds() + 15) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise ValueError(f"Provider runner rejected Codex request: {detail[:1200]}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Provider runner is not reachable at {runner_url}: {exc}") from exc
    payload = json.loads(body)
    if not payload.get("ok"):
        raise ValueError(str(payload.get("error") or "Provider runner failed."))
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError("Provider runner returned an invalid Codex result.")
    return {
        "response": str(result.get("response") or ""),
        "run_path": str(result.get("run_path") or ""),
        "log_path": str(result.get("log_path") or ""),
    }


def provider_runner_repo_root(root: Path) -> str:
    return str(os.environ.get("LIFE_OS_PROVIDER_RUNNER_REPO_ROOT") or root.resolve()).strip()


def write_codex_transcript(
    transcript_path: Path,
    command: list[str],
    returncode: int | str | None,
    stdout: str,
    stderr: str,
    *,
    timeout: int | None = None,
) -> None:
    lines = [
        f"command: {json.dumps(command, ensure_ascii=False)}",
    ]
    if timeout is not None:
        lines.append(f"timeout_seconds: {timeout}")
    lines.extend(
        [
            f"returncode: {returncode}",
            "",
            "## stdout",
            (stdout or "")[-8000:],
            "",
            "## stderr",
            (stderr or "")[-8000:],
        ]
    )
    transcript_path.write_text("\n".join(lines), encoding="utf-8")


def codex_timeout_seconds(value: int | str | None = None) -> int:
    raw = value if value is not None else os.environ.get("LIFE_OS_CODEX_TIMEOUT_SECONDS")
    try:
        parsed = int(raw or str(DEFAULT_CODEX_TIMEOUT_SECONDS))
    except ValueError:
        return DEFAULT_CODEX_TIMEOUT_SECONDS
    return min(max(parsed, 15), 1800)


def send_sse(handler: Any, result: dict[str, Any]) -> None:
    events = [
        ("status", {"phase": "preparing_context", "label": "preparing context", "message": "Resolved Life OS agent context."}),
        ("status", {"phase": "completed", "label": "completed", "message": "Prepared local agent answer."}),
        ("result", result),
    ]
    body = "".join(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for event, data in events).encode("utf-8")
    handler.send_response(200)
    handler._send_cors_headers()
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def markdownish_to_html(text: str) -> str:
    raw = text.strip()
    if not raw:
        return ""
    blocks: list[str] = []
    list_items: list[str] = []

    def flush_list() -> None:
        if list_items:
            blocks.append("<ul>" + "".join(f"<li>{item}</li>" for item in list_items) + "</ul>")
            list_items.clear()

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            flush_list()
            continue
        heading = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if heading:
            flush_list()
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{html.escape(heading.group(2))}</h{level}>")
            continue
        if stripped.startswith("- "):
            list_items.append(html.escape(stripped[2:]))
            continue
        flush_list()
        blocks.append(f"<p>{html.escape(stripped)}</p>")
    flush_list()
    return "".join(blocks)


def html_to_text(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).strip()


def markdown_title(text: str, fallback: str) -> str:
    match = re.search(r"^#\s+(.+?)\s*$", text, flags=re.MULTILINE)
    return match.group(1).strip() if match else fallback


def safe_markdown_path(root: Path, value: str) -> Path:
    if not value:
        raise ValueError("ticket path is required")
    raw = Path(value)
    if raw.is_absolute() or ".." in raw.parts or ".git" in raw.parts or value.startswith("~"):
        raise ValueError(f"Unsafe ticket path: {value}")
    path = (root / raw).resolve()
    path.relative_to(root.resolve())
    if path.suffix != ".md":
        raise ValueError("Only Markdown ticket paths are accepted")
    if not path.exists():
        raise ValueError(f"Ticket path does not exist: {value}")
    return path


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 10_000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise ValueError(f"Could not create unique path for {path}")


def root_rel(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def clean_text(value: Any, default: str = "") -> str:
    text = str(value if value is not None else default).strip()
    return text or default


def safe_id(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    if not normalized or not normalized[0].isalpha():
        normalized = f"item_{normalized}"
    return normalized[:120]


def slugify(value: str, default: str = "item") -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return (slug or default)[:120]


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M%S")


def check_safe_content(text: str) -> None:
    if len(text) > 200_000:
        raise ValueError("content too large")
    if re.search(r"\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{24,}", text, re.I):
        raise ValueError("potential secret detected")
