"""Persistent Life OS general chat state."""

from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback for local dev only.
    fcntl = None  # type: ignore[assignment]


STATE_RELATIVE_PATH = Path("projects/life-os/artifacts/life-os-chat-state.json")
STATE_LOCK = RLock()


def load_chat_state(root: Path) -> dict[str, Any]:
    path = chat_state_path(root)
    if not path.exists():
        return empty_state()
    with STATE_LOCK:
        with chat_state_file_lock(root, exclusive=False):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return empty_state()
    return normalize_state(data) if isinstance(data, dict) else empty_state()


def save_chat_state(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    with STATE_LOCK:
        with chat_state_file_lock(root, exclusive=True):
            normalized = normalize_state(state)
            normalized["updatedAt"] = utc_now()
            path = chat_state_path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_name(f"{path.name}.{id(normalized)}.tmp")
            tmp_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            tmp_path.replace(path)
            return normalized


def chat_state_path(root: Path) -> Path:
    return root / STATE_RELATIVE_PATH


@contextmanager
def chat_state_file_lock(root: Path, *, exclusive: bool):
    path = chat_state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def chat_threads_payload(root: Path, *, tenant_id: str = "") -> dict[str, Any]:
    state = load_chat_state(root)
    threads = [thread_summary(thread, state=state) for thread in state["threads"].values() if isinstance(thread, dict)]
    if tenant_id:
        threads = [thread for thread in threads if str(thread.get("tenantId") or "") == tenant_id]
    threads = sorted(threads, key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
    return {"ok": True, "threads": threads}


def chat_thread_payload(root: Path, thread_id: str, *, tenant_id: str = "") -> dict[str, Any]:
    state = load_chat_state(root)
    thread = state["threads"].get(thread_id)
    if not isinstance(thread, dict):
        return {"ok": False, "error": "chat thread not found"}
    if tenant_id and str(thread.get("tenantId") or "") != tenant_id:
        return {"ok": False, "error": "chat thread not found"}
    return {"ok": True, "thread": thread, "runs": runs_for_thread(state, thread_id)}


def start_chat_run(
    root: Path,
    *,
    thread_id: str,
    tenant_id: str,
    user_id: str,
    project_id: str,
    provider: str,
    prompt: str,
    intent: str,
    selected_skills: list[dict[str, str]],
    prompt_packet_path: str,
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_chat_state(root)
        thread = state["threads"].get(thread_id) or new_thread(thread_id, tenant_id=tenant_id, user_id=user_id, project_id=project_id, prompt=prompt)
        thread["tenantId"] = tenant_id
        thread["userId"] = user_id
        thread["projectId"] = project_id
        run_id = next_id("chat-run")
        user_message = {
            "id": next_id("chat-msg"),
            "role": "user",
            "text": prompt,
            "provider": provider,
            "runId": run_id,
            "createdAt": utc_now(),
        }
        thread["messages"] = [*list(thread.get("messages") or []), user_message]
        thread["runIds"] = unique_list([*list(thread.get("runIds") or []), run_id])
        thread["title"] = thread.get("title") or title_from_prompt(prompt)
        thread["updatedAt"] = utc_now()
        run = {
            "id": run_id,
            "threadId": thread_id,
            "surface": "chat",
            "tenantId": tenant_id,
            "userId": user_id,
            "projectId": project_id,
            "provider": provider,
            "status": "running",
            "intent": intent,
            "prompt": prompt,
            "promptPacketPath": prompt_packet_path,
            "selectedSkills": selected_skills,
            "runPath": "",
            "logPath": "",
            "error": "",
            "events": [
                chat_run_event("started", "Chat run started.", phase="running"),
            ],
            "createdAt": utc_now(),
            "startedAt": utc_now(),
            "completedAt": "",
            "updatedAt": utc_now(),
        }
        state["threads"][thread_id] = thread
        state["runs"][run_id] = run
        save_chat_state(root, state)
        return {"thread": thread, "run": run, "user_message": user_message}


def complete_chat_run(
    root: Path,
    run_id: str,
    *,
    response: str,
    run_path: str = "",
    log_path: str = "",
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_chat_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown chat run: {run_id}")
        thread_id = str(run.get("threadId") or "")
        thread = state["threads"].get(thread_id)
        if not isinstance(thread, dict):
            raise ValueError(f"Unknown chat thread: {thread_id}")
        assistant_message = {
            "id": next_id("chat-msg"),
            "role": "assistant",
            "text": response,
            "provider": run.get("provider") or "",
            "runId": run_id,
            "createdAt": utc_now(),
        }
        thread["messages"] = [*list(thread.get("messages") or []), assistant_message]
        thread["updatedAt"] = utc_now()
        run.update(
            {
                "status": "completed",
                "response": response,
                "runPath": run_path,
                "logPath": log_path,
                "completedAt": utc_now(),
                "updatedAt": utc_now(),
            }
        )
        run["events"] = [*list(run.get("events") or []), chat_run_event("completed", "Chat run completed.", phase="completed")]
        state["threads"][thread_id] = thread
        state["runs"][run_id] = run
        save_chat_state(root, state)
        return {"thread": thread, "run": run, "message": assistant_message}


def update_chat_run_prompt_packet(root: Path, run_id: str, prompt_packet_path: str) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_chat_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown chat run: {run_id}")
        run["promptPacketPath"] = prompt_packet_path
        run["updatedAt"] = utc_now()
        run["events"] = [*list(run.get("events") or []), chat_run_event("context", "PromptPacket and context prepared.", phase="context")]
        state["runs"][run_id] = run
        save_chat_state(root, state)
        return {"run": run}


def append_chat_run_event(
    root: Path,
    run_id: str,
    event: str,
    message: str,
    *,
    phase: str = "",
    text: str = "",
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_chat_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown chat run: {run_id}")
        run["events"] = [
            *list(run.get("events") or []),
            chat_run_event(event, message, phase=phase, text=text, raw=raw),
        ][-160:]
        run["updatedAt"] = utc_now()
        state["runs"][run_id] = run
        save_chat_state(root, state)
        return {"run": run}


def fail_chat_run(root: Path, run_id: str, error: str) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_chat_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown chat run: {run_id}")
        thread_id = str(run.get("threadId") or "")
        thread = state["threads"].get(thread_id)
        if isinstance(thread, dict):
            thread["messages"] = [
                *list(thread.get("messages") or []),
                {
                    "id": next_id("chat-msg"),
                    "role": "assistant",
                    "text": f"Life OS chat run failed: {error}",
                    "provider": run.get("provider") or "",
                    "runId": run_id,
                    "createdAt": utc_now(),
                },
            ]
            thread["updatedAt"] = utc_now()
            state["threads"][thread_id] = thread
        run.update({"status": "failed", "error": error, "completedAt": utc_now(), "updatedAt": utc_now()})
        run["events"] = [*list(run.get("events") or []), chat_run_event("failed", error, phase="failed")]
        state["runs"][run_id] = run
        save_chat_state(root, state)
        return {"thread": thread, "run": run}


def empty_state() -> dict[str, Any]:
    return {"threads": {}, "runs": {}, "updatedAt": utc_now()}


def chat_run_event(event: str, message: str, *, phase: str = "", text: str = "", raw: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": next_id("chat-event"),
        "event": event,
        "phase": phase or event,
        "message": message,
        "text": text,
        "raw": raw or {},
        "createdAt": utc_now(),
    }


def normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "threads": state.get("threads") if isinstance(state.get("threads"), dict) else {},
        "runs": state.get("runs") if isinstance(state.get("runs"), dict) else {},
        "updatedAt": state.get("updatedAt") or utc_now(),
    }


def new_thread(thread_id: str, *, tenant_id: str, user_id: str, project_id: str, prompt: str) -> dict[str, Any]:
    now = utc_now()
    return {
        "id": thread_id,
        "surface": "chat",
        "tenantId": tenant_id,
        "userId": user_id,
        "projectId": project_id,
        "title": title_from_prompt(prompt),
        "messages": [],
        "runIds": [],
        "createdAt": now,
        "updatedAt": now,
    }


def new_thread_id(*, tenant_id: str, user_id: str) -> str:
    return safe_id(f"chat-{tenant_id or 'local'}-{user_id or 'user'}-{int(time.time() * 1000)}")


def thread_summary(thread: dict[str, Any], *, state: dict[str, Any] | None = None) -> dict[str, Any]:
    messages = [item for item in list(thread.get("messages") or []) if isinstance(item, dict)]
    latest_run = latest_run_for_thread(state, str(thread.get("id") or "")) if state else {}
    return {
        "id": thread.get("id") or "",
        "surface": "chat",
        "tenantId": thread.get("tenantId") or "",
        "userId": thread.get("userId") or "",
        "projectId": thread.get("projectId") or "",
        "title": thread.get("title") or "Untitled chat",
        "messageCount": len(messages),
        "lastMessage": str((messages[-1] if messages else {}).get("text") or "")[:240],
        "latestRunId": latest_run.get("id") or "",
        "latestRunStatus": latest_run.get("status") or "",
        "createdAt": thread.get("createdAt") or "",
        "updatedAt": thread.get("updatedAt") or "",
    }


def runs_for_thread(state: dict[str, Any], thread_id: str) -> list[dict[str, Any]]:
    runs = [run for run in state["runs"].values() if isinstance(run, dict) and run.get("threadId") == thread_id]
    return sorted(runs, key=lambda item: str(item.get("updatedAt") or ""), reverse=True)


def latest_run_for_thread(state: dict[str, Any] | None, thread_id: str) -> dict[str, Any]:
    if not state or not thread_id:
        return {}
    runs = runs_for_thread(state, thread_id)
    return runs[0] if runs else {}


def title_from_prompt(prompt: str) -> str:
    text = " ".join(str(prompt or "").split())
    return (text[:68] + "...") if len(text) > 70 else text or "New chat"


def next_id(prefix: str) -> str:
    return safe_id(f"{prefix}-{int(time.time() * 1000)}-{time.time_ns() % 1000000}")


def unique_list(values: list[Any]) -> list[Any]:
    result = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


def safe_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "").strip()).strip("-").lower()
    return cleaned or "chat"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
