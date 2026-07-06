"""Life OS general chat bridge backed by provider-neutral runs."""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_context import build_agent_context_packet, render_agent_context_packet
from .chat_state import (
    append_chat_run_event,
    chat_thread_payload,
    chat_threads_payload,
    complete_chat_run,
    fail_chat_run,
    new_thread_id,
    start_chat_run,
    update_chat_run_prompt_packet,
)
from .providers import normalize_provider


DEFAULT_TENANT_ID = "local-default"
DEFAULT_USER_ID = "alex"
DEFAULT_PROVIDER = "codex_cli"
DEFAULT_SANDBOX = "workspace-write"


def chat_message(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    prepared = prepare_chat_run(root, payload)
    started = start_prepared_chat_run(root, prepared)
    run = started["run"]
    if not prepared["execute_provider"]:
        response = dry_run_response(prepared["prompt_packet_path"], prepared["selected_skills"])
        completed = complete_chat_run(root, str(run["id"]), response=response)
        return chat_response_payload(completed, response=response, prompt_packet_path=prepared["prompt_packet_path"])
    result = execute_chat_run(
        root,
        run_id=str(run["id"]),
        provider=prepared["provider"],
        provider_prompt=prepared["provider_prompt"],
        sandbox=prepared["sandbox"],
    )
    payload = chat_response_payload(
        result["completed"],
        response=result.get("response", ""),
        prompt_packet_path=prepared["prompt_packet_path"],
    )
    if not result["ok"]:
        payload.update({"ok": False, "error": result.get("error", "")})
    return payload


def chat_start(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    prompt = clean_text(payload.get("prompt") or payload.get("message") or "")
    if not prompt:
        raise ValueError("prompt is required")
    tenant_id = clean_text(payload.get("tenant_id") or DEFAULT_TENANT_ID)
    user_id = clean_text(payload.get("user_id") or DEFAULT_USER_ID)
    project_id = clean_text(payload.get("project_id") or "")
    provider = normalize_provider(clean_text(payload.get("provider") or DEFAULT_PROVIDER))
    sandbox = clean_text(payload.get("sandbox") or DEFAULT_SANDBOX)
    thread_id = clean_text(payload.get("thread_id") or "") or new_thread_id(tenant_id=tenant_id, user_id=user_id)
    execute_provider = bool(payload.get("execute_provider", True))
    intent = infer_chat_intent(prompt)
    selected_skills = select_chat_skills(root, prompt, intent)
    prior_thread = chat_thread_payload(root, thread_id, tenant_id=tenant_id)
    recent_messages = []
    if prior_thread.get("ok") and isinstance(prior_thread.get("thread"), dict):
        recent_messages = list(prior_thread["thread"].get("messages") or [])[-8:]
    started = start_chat_run(
        root,
        thread_id=thread_id,
        tenant_id=tenant_id,
        user_id=user_id,
        project_id=project_id,
        provider=provider,
        prompt=prompt,
        intent=intent,
        selected_skills=selected_skills,
        prompt_packet_path="",
    )
    run = started["run"]
    if not execute_provider:
        response = dry_run_response("", selected_skills)
        completed = complete_chat_run(root, str(run["id"]), response=response)
        return chat_response_payload(completed, response=response, prompt_packet_path="")
    launch_chat_run_worker(
        root,
        run_id=str(run["id"]),
        prompt=prompt,
        provider=provider,
        project_id=project_id,
        tenant_id=tenant_id,
        selected_skills=selected_skills,
        recent_messages=recent_messages,
        sandbox=sandbox,
        context_profile=payload.get("context_profile") if isinstance(payload.get("context_profile"), str) else None,
        thread_id=thread_id,
        user_id=user_id,
        intent=intent,
    )
    return chat_response_payload(started, response="", prompt_packet_path="")


def prepare_chat_run(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    prompt = clean_text(payload.get("prompt") or payload.get("message") or "")
    if not prompt:
        raise ValueError("prompt is required")
    tenant_id = clean_text(payload.get("tenant_id") or DEFAULT_TENANT_ID)
    user_id = clean_text(payload.get("user_id") or DEFAULT_USER_ID)
    project_id = clean_text(payload.get("project_id") or "")
    provider = normalize_provider(clean_text(payload.get("provider") or DEFAULT_PROVIDER))
    sandbox = clean_text(payload.get("sandbox") or DEFAULT_SANDBOX)
    thread_id = clean_text(payload.get("thread_id") or "") or new_thread_id(tenant_id=tenant_id, user_id=user_id)
    execute_provider = bool(payload.get("execute_provider", True))
    intent = infer_chat_intent(prompt)
    selected_skills = select_chat_skills(root, prompt, intent)
    prior_thread = chat_thread_payload(root, thread_id, tenant_id=tenant_id)
    recent_messages = []
    if prior_thread.get("ok") and isinstance(prior_thread.get("thread"), dict):
        recent_messages = list(prior_thread["thread"].get("messages") or [])[-8:]
    context_packet = build_agent_context_packet(
        root,
        surface="general_chat",
        tenant_id=tenant_id,
        project_id=project_id,
        query=prompt,
        context_profile=payload.get("context_profile") if isinstance(payload.get("context_profile"), str) else None,
        include_project_attachments=bool(project_id),
    )
    provider_prompt = build_provider_prompt(
        prompt=prompt,
        provider=provider,
        project_id=project_id,
        intent=intent,
        selected_skills=selected_skills,
        context_packet=context_packet,
        recent_messages=recent_messages,
    )
    prompt_packet = {
        "schema_version": "life-os-chat-prompt/v1",
        "surface": "general_chat",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "project_id": project_id,
        "thread_id": thread_id,
        "provider": provider,
        "sandbox": sandbox,
        "intent": intent,
        "user_prompt": prompt,
        "selected_skills": selected_skills,
        "context_packet": context_packet,
        "provider_prompt": provider_prompt,
        "created_at": utc_now(),
    }
    prompt_packet_path = write_prompt_packet(root, thread_id, prompt_packet)
    return {
        "thread_id": thread_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "project_id": project_id,
        "provider": provider,
        "sandbox": sandbox,
        "prompt": prompt,
        "intent": intent,
        "selected_skills": selected_skills,
        "provider_prompt": provider_prompt,
        "prompt_packet_path": prompt_packet_path,
        "execute_provider": execute_provider,
    }


def start_prepared_chat_run(root: Path, prepared: dict[str, Any]) -> dict[str, Any]:
    return start_chat_run(
        root,
        thread_id=str(prepared["thread_id"]),
        tenant_id=str(prepared["tenant_id"]),
        user_id=str(prepared["user_id"]),
        project_id=str(prepared["project_id"]),
        provider=str(prepared["provider"]),
        prompt=str(prepared["prompt"]),
        intent=str(prepared["intent"]),
        selected_skills=list(prepared["selected_skills"]),
        prompt_packet_path=str(prepared["prompt_packet_path"]),
    )


def launch_chat_run_worker(
    root: Path,
    *,
    run_id: str,
    prompt: str,
    provider: str,
    project_id: str,
    tenant_id: str,
    user_id: str,
    selected_skills: list[dict[str, str]],
    recent_messages: list[Any],
    sandbox: str,
    context_profile: str | None,
    thread_id: str,
    intent: str,
) -> None:
    thread = threading.Thread(
        target=execute_chat_run_from_request,
        args=(root,),
        kwargs={
            "run_id": run_id,
            "prompt": prompt,
            "provider": provider,
            "project_id": project_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "selected_skills": selected_skills,
            "recent_messages": recent_messages,
            "sandbox": sandbox,
            "context_profile": context_profile,
            "thread_id": thread_id,
            "intent": intent,
        },
        daemon=True,
    )
    thread.start()


def execute_chat_run_from_request(
    root: Path,
    *,
    run_id: str,
    prompt: str,
    provider: str,
    project_id: str,
    tenant_id: str,
    user_id: str,
    selected_skills: list[dict[str, str]],
    recent_messages: list[Any],
    sandbox: str,
    context_profile: str | None,
    thread_id: str,
    intent: str,
) -> dict[str, Any]:
    try:
        context_packet = build_agent_context_packet(
            root,
            surface="general_chat",
            tenant_id=tenant_id,
            project_id=project_id,
            query=prompt,
            context_profile=context_profile,
            include_project_attachments=bool(project_id),
        )
        provider_prompt = build_provider_prompt(
            prompt=prompt,
            provider=provider,
            project_id=project_id,
            intent=intent,
            selected_skills=selected_skills,
            context_packet=context_packet,
            recent_messages=recent_messages,
        )
        prompt_packet = {
            "schema_version": "life-os-chat-prompt/v1",
            "surface": "general_chat",
            "tenant_id": tenant_id,
            "user_id": user_id,
            "project_id": project_id,
            "thread_id": thread_id,
            "provider": provider,
            "sandbox": sandbox,
            "intent": intent,
            "user_prompt": prompt,
            "selected_skills": selected_skills,
            "context_packet": context_packet,
            "provider_prompt": provider_prompt,
            "created_at": utc_now(),
        }
        prompt_packet_path = write_prompt_packet(root, thread_id, prompt_packet)
        update_chat_run_prompt_packet(root, run_id, prompt_packet_path)
        return execute_chat_run(root, run_id=run_id, provider=provider, provider_prompt=provider_prompt, sandbox=sandbox)
    except Exception as exc:
        failed = fail_chat_run(root, run_id, str(exc))
        return {"ok": False, "completed": failed, "response": "", "error": str(exc)}


def execute_chat_run(root: Path, *, run_id: str, provider: str, provider_prompt: str, sandbox: str) -> dict[str, Any]:
    try:
        if provider != "codex_cli":
            raise ValueError(f"Provider `{provider}` is not executable from general chat yet.")
        from .agent_bridge import run_codex_cli_prompt

        def on_event(event: dict[str, Any]) -> None:
            append_chat_run_event(
                root,
                run_id,
                str(event.get("event") or "codex_event"),
                str(event.get("message") or event.get("text") or ""),
                phase=str(event.get("phase") or ""),
                text=str(event.get("text") or ""),
                raw=event.get("raw") if isinstance(event.get("raw"), dict) else None,
            )

        result = run_codex_cli_prompt(root, "chat", provider_prompt, sandbox=sandbox, event_callback=on_event)
        response = str(result.get("response") or "")
        completed = complete_chat_run(
            root,
            run_id,
            response=response,
            run_path=str(result.get("run_path") or ""),
            log_path=str(result.get("log_path") or ""),
        )
        return {"ok": True, "completed": completed, "response": response}
    except Exception as exc:
        failed = fail_chat_run(root, run_id, str(exc))
        return {"ok": False, "completed": failed, "response": "", "error": str(exc)}


def chat_response_payload(completed: dict[str, Any], *, response: str, prompt_packet_path: str) -> dict[str, Any]:
    run = completed.get("run") if isinstance(completed.get("run"), dict) else {}
    thread = completed.get("thread") if isinstance(completed.get("thread"), dict) else {}
    message = completed.get("message") if isinstance(completed.get("message"), dict) else {}
    return {
        "ok": bool(run.get("status") != "failed"),
        "thread": thread,
        "message": message,
        "run": run,
        "response": response,
        "prompt_packet_path": prompt_packet_path,
    }


def build_provider_prompt(
    *,
    prompt: str,
    provider: str,
    project_id: str,
    intent: str,
    selected_skills: list[dict[str, str]],
    context_packet: dict[str, Any],
    recent_messages: list[Any],
) -> str:
    return "\n".join(
        [
            "You are Life OS Agent in the general chat surface.",
            "This chat is the front door to Life OS, not a Plane ticket and not a wiki selection.",
            "Answer the user's latest message directly in the user's language.",
            "Use the selected Life OS skills when they are relevant; read the listed SKILL.md files before acting when useful.",
            "If this is an ordinary question, answer compactly and cite local context files used when relevant.",
            "If this is a repository change request and the runtime allows tools, make bounded edits, run the smallest relevant validation, and report changed files.",
            "If the user asks to create a ticket, save a note, save to wiki, or launch a future runtime, explain the intended action and return the content that should be saved; do not pretend an unavailable tool was executed.",
            "If external/current facts are needed and the runtime has no web/search access, state that blocker instead of fabricating sources.",
            "",
            "Run metadata:",
            f"- Provider: {provider}",
            f"- Intent: {intent}",
            f"- Project id: {project_id or '_general_'}",
            "",
            "Selected skills:",
            render_selected_skills(selected_skills),
            "",
            render_agent_context_packet(context_packet, title="Life OS general chat context"),
            "",
            "Recent chat messages:",
            render_recent_messages(recent_messages),
            "",
            "Latest user message:",
            prompt,
        ]
    )


def infer_chat_intent(prompt: str) -> str:
    text = prompt.lower()
    if any(word in text for word in ("ticket", "тикет", "task", "задач", "issue")):
        return "create_or_update_task"
    if any(word in text for word in ("save", "сохрани", "note", "замет", "wiki", "вики")):
        return "save_to_knowledge"
    if any(word in text for word in ("repo", "repository", "код", "frontend", "backend", "fix", "implement", "исправ", "реализ")):
        return "repo_change_or_technical_task"
    if any(word in text for word in ("research", "найди", "поиск", "paper", "источник", "competitor", "конкурент")):
        return "research_answer"
    if any(word in text for word in ("project", "проект", "roadmap", "план")):
        return "project_context_answer"
    return "general_answer"


def select_chat_skills(root: Path, prompt: str, intent: str) -> list[dict[str, str]]:
    skill_ids = ["answer-harness"]
    if intent == "repo_change_or_technical_task":
        skill_ids = ["coding-feature-implementation", "coding-provider-adapter", "coding-test-first"]
    elif intent == "research_answer":
        skill_ids = ["research-synthesis", "answer-harness"]
    elif intent == "project_context_answer":
        skill_ids = ["personal-operating-system", "product-idea-triage"]
    elif intent == "save_to_knowledge":
        skill_ids = ["life-os-learn-from-feedback", "answer-harness"]
    elif intent == "create_or_update_task":
        skill_ids = ["coding-plan-execution-discipline", "product-experiment-design"]

    selected = []
    for skill_id in unique_list(skill_ids):
        path = root / ".agents/skills" / skill_id / "SKILL.md"
        if path.exists():
            selected.append({"id": skill_id, "local_path": str(path.relative_to(root))})
    return selected


def write_prompt_packet(root: Path, thread_id: str, prompt_packet: dict[str, Any]) -> str:
    run_dir = root / "projects/life-os/runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    path = unique_path(run_dir / f"{utc_stamp()}-{safe_slug(thread_id)}-prompt-packet.json")
    path.write_text(json.dumps(prompt_packet, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(path.relative_to(root))


def dry_run_response(prompt_packet_path: str, selected_skills: list[dict[str, str]]) -> str:
    skills = ", ".join(skill["id"] for skill in selected_skills) or "none"
    return f"Life OS chat dry run is ready. PromptPacket: `{prompt_packet_path}`. Selected skills: {skills}."


def render_selected_skills(skills: list[dict[str, str]]) -> str:
    return "\n".join(f"- {skill.get('id')}: {skill.get('local_path')}" for skill in skills) if skills else "_none_"


def render_recent_messages(messages: list[Any]) -> str:
    rows = []
    for message in messages[-8:]:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "message")
        text = " ".join(str(message.get("text") or "").split())
        rows.append(f"- {role}: {text[:700]}")
    return "\n".join(rows) if rows else "_none_"


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def unique_list(values: list[str]) -> list[str]:
    result = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    for index in range(2, 1000):
        candidate = parent / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise ValueError(f"Could not allocate unique path for {path}")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M%S")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def safe_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-").lower()[:90] or "chat"
