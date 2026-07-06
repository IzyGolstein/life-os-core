"""Persistent Life OS Agent thread/run state for the Plane pilot."""

from __future__ import annotations

import hashlib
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

STATE_RELATIVE_PATH = Path("projects/life-os/artifacts/plane-agent-state.json")
STATE_LOCK = RLock()
ACTIVE_RUN_STATUSES = {"waiting_for_approval", "queued", "running", "canceling"}
TERMINAL_RUN_STATUSES = {"completed", "failed", "canceled", "stopped"}


def load_agent_state(root: Path) -> dict[str, Any]:
    path = agent_state_path(root)
    if not path.exists():
        return empty_state()
    last_error: json.JSONDecodeError | None = None
    for attempt in range(3):
        with STATE_LOCK:
            with agent_state_file_lock(root, exclusive=False):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    last_error = exc
                else:
                    if not isinstance(data, dict):
                        return empty_state()
                    return normalize_state(data)
        if attempt < 2:
            time.sleep(0.05)
    assert last_error is not None
    raise last_error


def save_agent_state(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    with STATE_LOCK:
        with agent_state_file_lock(root, exclusive=True):
            normalized = normalize_state(state)
            normalized["updatedAt"] = utc_now()
            path = agent_state_path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_name(f"{path.name}.{id(normalized)}.tmp")
            tmp_path.write_text(
                json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            tmp_path.replace(path)
            return normalized


def agent_state_path(root: Path) -> Path:
    return root / STATE_RELATIVE_PATH


@contextmanager
def agent_state_file_lock(root: Path, *, exclusive: bool):
    path = agent_state_path(root)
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


def create_issue_agent_run(
    root: Path,
    issue_id: str,
    source_comment: dict[str, Any],
    *,
    provider: str = "codex_cli",
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        tenant_id = str(source_comment.get("tenant_id") or "")
        project_id = str(source_comment.get("project_id") or "")
        thread_id = issue_thread_id(issue_id, project_id=project_id, tenant_id=tenant_id)
        thread = state["threads"].get(thread_id) or new_thread(thread_id, "issue", issue_id, "", "")
        thread["tenantId"] = tenant_id
        thread["projectId"] = project_id
        append_message_once(
            thread,
            {
                "id": message_id("msg"),
                "role": "user",
                "text": str(source_comment.get("comment_stripped") or ""),
                "html": str(source_comment.get("comment_html") or ""),
                "sourceCommentId": str(source_comment.get("id") or ""),
                "createdAt": source_comment.get("created_at") or utc_now(),
            },
            unique_key="sourceCommentId",
        )
        run_id = next_run_id(state)
        plan = {
            "tenantId": tenant_id,
            "projectId": project_id,
        }
        run = {
            "id": run_id,
            "threadId": thread_id,
            "surface": "issue",
            "issueId": issue_id,
            "pageId": "",
            "provider": provider,
            "status": "queued",
            "sourceCommentId": str(source_comment.get("id") or ""),
            "sourcePrompt": str(source_comment.get("comment_stripped") or ""),
            "runPath": "",
            "logPath": "",
            "artifacts": [],
            "commentId": "",
            "error": "",
            "cancelRequested": False,
            "parentRunId": "",
            "plan": plan,
            "skills": [],
            "skillIds": [],
            "sandbox": "workspace-write",
            "createdAt": utc_now(),
            "startedAt": "",
            "completedAt": "",
            "updatedAt": utc_now(),
        }
        thread["runIds"] = unique_list([*thread.get("runIds", []), run_id])
        thread["updatedAt"] = utc_now()
        state["threads"][thread_id] = thread
        state["runs"][run_id] = run
        append_event(state, run_id, "prompt", "queued", "Agent run queued from Plane comment.")
        save_agent_state(root, state)
        return run


def create_issue_agent_plan(
    root: Path,
    issue_id: str,
    *,
    provider: str = "codex_cli",
    source_prompt: str = "",
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        run_id = next_run_id(state)
        now = utc_now()
        run_plan = dict(plan or {})
        tenant_id = str(run_plan.get("tenantId") or "")
        project_id = str(run_plan.get("projectId") or "")
        thread_id = issue_thread_id(issue_id, project_id=project_id, tenant_id=tenant_id)
        thread = state["threads"].get(thread_id) or new_thread(thread_id, "issue", issue_id, "", "")
        thread["tenantId"] = tenant_id
        thread["projectId"] = project_id
        run = {
            "id": run_id,
            "threadId": thread_id,
            "surface": "issue",
            "issueId": issue_id,
            "pageId": "",
            "provider": provider,
            "status": "waiting_for_approval",
            "sourceCommentId": "",
            "sourcePrompt": source_prompt,
            "runPath": "",
            "logPath": "",
            "artifacts": [],
            "commentId": "",
            "error": "",
            "cancelRequested": False,
            "parentRunId": str(run_plan.get("parentRunId") or ""),
            "plan": run_plan,
            "skills": list(run_plan.get("skills") or []),
            "skillIds": list(run_plan.get("skillIds") or []),
            "sandbox": str(run_plan.get("sandbox") or "workspace-write"),
            "createdAt": now,
            "startedAt": "",
            "completedAt": "",
            "updatedAt": now,
        }
        thread["runIds"] = unique_list([*thread.get("runIds", []), run_id])
        thread["updatedAt"] = now
        state["threads"][thread_id] = thread
        state["runs"][run_id] = run
        append_event(state, run_id, "plan", "waiting_for_approval", "Agent preflight plan is waiting for explicit approval.")
        save_agent_state(root, state)
        return run


def queue_issue_agent_run(root: Path, run_id: str) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown run: {run_id}")
        status = str(run.get("status") or "")
        if status in {"queued", "running"}:
            return run
        if status != "waiting_for_approval":
            raise ValueError(f"Run `{run_id}` cannot be started from status `{status}`")
        run.update({"status": "queued", "updatedAt": utc_now()})
        append_event(state, run_id, "action", "queued", "Run approved from Plane and queued for provider execution.")
        save_agent_state(root, state)
        return run


def mark_run_running(root: Path, run_id: str) -> dict[str, Any]:
    return update_run(root, run_id, {"status": "running", "startedAt": utc_now()}, event=("action", "running", "Codex is running."))


def request_cancel_issue_agent_run(root: Path, run_id: str) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown run: {run_id}")
        status = str(run.get("status") or "")
        if status in TERMINAL_RUN_STATUSES:
            raise ValueError(f"Run `{run_id}` cannot be canceled from status `{status}`")
        if status in {"waiting_for_approval", "queued"}:
            run.update({"status": "canceled", "cancelRequested": True, "completedAt": utc_now(), "updatedAt": utc_now()})
            append_event(state, run_id, "action", "canceled", "Run canceled before provider execution.")
        else:
            run.update({"status": "canceling", "cancelRequested": True, "updatedAt": utc_now()})
            append_event(state, run_id, "action", "canceling", "Cancel requested; waiting for provider process to stop.")
        save_agent_state(root, state)
        return run


def is_run_cancel_requested(root: Path, run_id: str) -> bool:
    try:
        run = get_run(root, run_id)
    except ValueError:
        return False
    return bool(run.get("cancelRequested")) or str(run.get("status") or "") in {"canceling", "canceled"}


def mark_run_canceled(
    root: Path,
    run_id: str,
    *,
    comment_id: str = "",
    error: str = "",
    log_path: str = "",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return update_run(
        root,
        run_id,
        {
            "status": "canceled",
            "error": error,
            "commentId": comment_id,
            "logPath": log_path,
            "artifacts": list(artifacts or []),
            "completedAt": utc_now(),
            "cancelRequested": True,
        },
        event=("action", "canceled", error or "Run canceled."),
    )


def retry_issue_agent_run(root: Path, run_id: str) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        source = state["runs"].get(run_id)
        if not isinstance(source, dict):
            raise ValueError(f"Unknown run: {run_id}")
        status = str(source.get("status") or "")
        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(f"Run `{run_id}` cannot be retried from status `{status}`")
        thread_id = str(source.get("threadId") or issue_thread_id(str(source.get("issueId") or "")))
        thread = state["threads"].get(thread_id) or new_thread(thread_id, "issue", str(source.get("issueId") or ""), "", "")
        retry_id = next_run_id(state)
        now = utc_now()
        plan = dict(source.get("plan") or {})
        plan["parentRunId"] = run_id
        retry = {
            "id": retry_id,
            "threadId": thread_id,
            "surface": source.get("surface") or "issue",
            "issueId": source.get("issueId") or "",
            "pageId": source.get("pageId") or "",
            "provider": source.get("provider") or "codex_cli",
            "status": "waiting_for_approval",
            "sourceCommentId": source.get("sourceCommentId") or "",
            "sourcePrompt": source.get("sourcePrompt") or "",
            "runPath": "",
            "logPath": "",
            "artifacts": [],
            "commentId": "",
            "error": "",
            "cancelRequested": False,
            "parentRunId": run_id,
            "plan": plan,
            "skills": list(source.get("skills") or []),
            "skillIds": list(source.get("skillIds") or []),
            "sandbox": str(source.get("sandbox") or "workspace-write"),
            "createdAt": now,
            "startedAt": "",
            "completedAt": "",
            "updatedAt": now,
        }
        thread["runIds"] = unique_list([*thread.get("runIds", []), retry_id])
        thread["updatedAt"] = now
        state["threads"][thread_id] = thread
        state["runs"][retry_id] = retry
        append_event(state, retry_id, "action", "waiting_for_approval", f"Retry created from {run_id}.")
        save_agent_state(root, state)
        return retry


def complete_issue_agent_run(
    root: Path,
    run_id: str,
    *,
    response: str,
    response_html: str,
    run_path: str,
    comment_id: str,
    log_path: str = "",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown run: {run_id}")
        thread = state["threads"].get(run.get("threadId"))
        if isinstance(thread, dict):
            thread["messages"] = list(thread.get("messages") or [])
            thread["messages"].append(
                {
                    "id": message_id("msg"),
                    "role": "agent",
                    "text": response,
                    "html": response_html,
                    "runId": run_id,
                    "commentId": comment_id,
                    "runPath": run_path,
                    "logPath": log_path,
                    "createdAt": utc_now(),
                }
            )
            thread["updatedAt"] = utc_now()
        run.update(
            {
                "status": "completed",
                "runPath": run_path,
                "logPath": log_path,
                "artifacts": list(artifacts or []),
                "commentId": comment_id,
                "error": "",
                "completedAt": utc_now(),
                "updatedAt": utc_now(),
            }
        )
        append_event(state, run_id, "response", "completed", "Agent response posted to Plane comments.")
        save_agent_state(root, state)
        return run


def fail_issue_agent_run(
    root: Path,
    run_id: str,
    error: str,
    *,
    comment_id: str = "",
    log_path: str = "",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return update_run(
        root,
        run_id,
        {
            "status": "failed",
            "error": error,
            "commentId": comment_id,
            "logPath": log_path,
            "artifacts": list(artifacts or []),
            "completedAt": utc_now(),
        },
        event=("error", "failed", error),
    )


def update_run(
    root: Path,
    run_id: str,
    updates: dict[str, Any],
    *,
    event: tuple[str, str, str] | None = None,
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        run = state["runs"].get(run_id)
        if not isinstance(run, dict):
            raise ValueError(f"Unknown run: {run_id}")
        run.update(updates)
        run["updatedAt"] = utc_now()
        if event:
            append_event(state, run_id, event[0], event[1], event[2])
        save_agent_state(root, state)
        return run


def agent_runs_payload(root: Path, *, issue_id: str = "", project_id: str = "", tenant_id: str = "") -> dict[str, Any]:
    state = load_agent_state(root)
    runs = [run for run in state["runs"].values() if isinstance(run, dict)]
    if issue_id:
        runs = [run for run in runs if run.get("issueId") == issue_id]
    if project_id:
        runs = [run for run in runs if str((run.get("plan") or {}).get("projectId") or "") == project_id]
    if tenant_id:
        runs = [run for run in runs if str((run.get("plan") or {}).get("tenantId") or "") == tenant_id]
    runs = sorted(runs, key=agent_run_sort_key, reverse=True)
    active = [run for run in runs if run.get("status") in ACTIVE_RUN_STATUSES]
    return {
        "ok": True,
        "active": active,
        "recent": runs[:10],
        "events": events_for_runs(state, [str(run.get("id") or "") for run in runs[:10]]),
    }


def agent_run_sort_key(run: dict[str, Any]) -> str:
    return str(run.get("updatedAt") or run.get("completedAt") or run.get("createdAt") or "")


def agent_run_artifacts_payload(root: Path, run_id: str) -> dict[str, Any]:
    run = get_run(root, run_id)
    artifacts = []
    for item in list(run.get("artifacts") or []):
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or "").strip()
        if not safe_run_relative_path(root, rel):
            continue
        artifacts.append(
            {
                "id": str(item.get("id") or rel),
                "kind": str(item.get("kind") or "file"),
                "label": str(item.get("label") or Path(rel).name),
                "path": rel,
                "url": f"/life-files/{rel}",
            }
        )
    for key, kind, label in [("runPath", "result", "Run result"), ("logPath", "log", "Run log")]:
        rel = str(run.get(key) or "").strip()
        if rel and safe_run_relative_path(root, rel) and not any(item["path"] == rel for item in artifacts):
            artifacts.append({"id": key, "kind": kind, "label": label, "path": rel, "url": f"/life-files/{rel}"})
    return {"ok": True, "run": run, "artifacts": artifacts}


def agent_run_log_payload(root: Path, run_id: str, *, max_chars: int = 16000) -> dict[str, Any]:
    run = get_run(root, run_id)
    log_path = str(run.get("logPath") or "").strip()
    if not log_path:
        return {"ok": True, "run": run, "log": "", "logPath": "", "url": ""}
    path = safe_run_relative_path(root, log_path)
    if not path:
        raise ValueError("run log is unavailable")
    text = path.read_text(encoding="utf-8", errors="replace")
    return {
        "ok": True,
        "run": run,
        "log": text[-max_chars:],
        "logPath": log_path,
        "url": f"/life-files/{log_path}",
        "truncated": len(text) > max_chars,
    }


def safe_run_relative_path(root: Path, raw_relative_path: str) -> Path | None:
    if not raw_relative_path:
        return None
    rel = Path(raw_relative_path)
    if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
        return None
    allowed = (Path("projects/life-os/runs"), Path("projects/life-os/artifacts"), Path("generated"))
    if not any(relative_path_has_prefix(rel, prefix) for prefix in allowed):
        return None
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    if not candidate.exists() or not candidate.is_file():
        return None
    return candidate


def relative_path_has_prefix(rel: Path, prefix: Path) -> bool:
    rel_parts = rel.parts
    prefix_parts = prefix.parts
    return len(rel_parts) >= len(prefix_parts) and rel_parts[: len(prefix_parts)] == prefix_parts


def get_run(root: Path, run_id: str) -> dict[str, Any]:
    run = load_agent_state(root)["runs"].get(run_id)
    if not isinstance(run, dict):
        raise ValueError(f"Unknown run: {run_id}")
    return run


def wiki_thread_payload(root: Path, page_id: str, selected_text: str, selection_anchor: str = "") -> dict[str, Any]:
    state = load_agent_state(root)
    thread_id = wiki_thread_id(page_id, selected_text, selection_anchor)
    thread = state["threads"].get(thread_id) or new_thread(
        thread_id, "wiki_selection", "", page_id, selected_text, selection_anchor
    )
    return {"ok": True, "thread": thread}


def wiki_threads_payload(root: Path, page_id: str) -> dict[str, Any]:
    state = load_agent_state(root)
    threads = [
        wiki_thread_summary(thread)
        for thread in state["threads"].values()
        if isinstance(thread, dict)
        and thread.get("surface") == "wiki_selection"
        and thread.get("pageId") == page_id
        and str(thread.get("selectionText") or "").strip()
        and len(list(thread.get("messages") or [])) > 0
    ]
    threads = sorted(threads, key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
    return {"ok": True, "threads": threads}


def append_wiki_exchange(
    root: Path,
    *,
    page_id: str,
    selected_text: str,
    selection_anchor: str = "",
    prompt: str,
    depth: str = "",
    provider: str,
    response: str,
    response_html: str,
    run_path: str,
) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_agent_state(root)
        thread_id = wiki_thread_id(page_id, selected_text, selection_anchor)
        thread = state["threads"].get(thread_id) or new_thread(
            thread_id, "wiki_selection", "", page_id, selected_text, selection_anchor
        )
        run_id = next_run_id(state)
        thread["messages"] = list(thread.get("messages") or [])
        thread["messages"].append(
            {
                "id": message_id("msg"),
                "role": "user",
                "text": prompt,
                "html": "",
                "depth": depth,
                "createdAt": utc_now(),
            }
        )
        thread["messages"].append(
            {
                "id": message_id("msg"),
                "role": "agent",
                "text": response,
                "html": response_html,
                "runId": run_id,
                "runPath": run_path,
                "createdAt": utc_now(),
            }
        )
        thread["runIds"] = unique_list([*thread.get("runIds", []), run_id])
        thread["updatedAt"] = utc_now()
        state["threads"][thread_id] = thread
        state["runs"][run_id] = {
            "id": run_id,
            "threadId": thread_id,
            "surface": "wiki_selection",
            "issueId": "",
            "pageId": page_id,
            "provider": provider,
            "status": "completed",
            "sourceCommentId": "",
            "sourcePrompt": prompt,
            "depth": depth,
            "runPath": run_path,
            "commentId": "",
            "error": "",
            "createdAt": utc_now(),
            "startedAt": utc_now(),
            "completedAt": utc_now(),
            "updatedAt": utc_now(),
        }
        append_event(state, run_id, "response", "completed", "Wiki agent response returned.")
        save_agent_state(root, state)
        return {"ok": True, "thread": thread, "run": state["runs"][run_id]}


def wiki_thread_summary(thread: dict[str, Any]) -> dict[str, Any]:
    messages = [message for message in list(thread.get("messages") or []) if isinstance(message, dict)]
    return {
        "id": str(thread.get("id") or ""),
        "pageId": str(thread.get("pageId") or ""),
        "selectionHash": str(thread.get("selectionHash") or ""),
        "selectionAnchor": str(thread.get("selectionAnchor") or ""),
        "selectionText": str(thread.get("selectionText") or ""),
        "messageCount": len(messages),
        "updatedAt": str(thread.get("updatedAt") or ""),
        "lastMessage": str(messages[-1].get("text") or "")[:240] if messages else "",
    }


def empty_state() -> dict[str, Any]:
    return {"threads": {}, "runs": {}, "events": {}, "updatedAt": utc_now()}


def normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "threads": state.get("threads") if isinstance(state.get("threads"), dict) else {},
        "runs": state.get("runs") if isinstance(state.get("runs"), dict) else {},
        "events": state.get("events") if isinstance(state.get("events"), dict) else {},
        "updatedAt": state.get("updatedAt") or utc_now(),
    }


def new_thread(
    thread_id: str,
    surface: str,
    issue_id: str,
    page_id: str,
    selected_text: str,
    selection_anchor: str = "",
) -> dict[str, Any]:
    now = utc_now()
    return {
        "id": thread_id,
        "surface": surface,
        "issueId": issue_id,
        "pageId": page_id,
        "selectionHash": text_hash(thread_identity_text(selected_text, selection_anchor)) if selected_text else "",
        "selectionAnchor": selection_anchor[:240],
        "selectionText": selected_text[:4000],
        "messages": [],
        "runIds": [],
        "createdAt": now,
        "updatedAt": now,
    }


def append_message_once(thread: dict[str, Any], message: dict[str, Any], *, unique_key: str) -> None:
    value = message.get(unique_key)
    messages = list(thread.get("messages") or [])
    if value and any(item.get(unique_key) == value for item in messages if isinstance(item, dict)):
        return
    messages.append(message)
    thread["messages"] = messages


def append_event(state: dict[str, Any], run_id: str, event_type: str, phase: str, message: str) -> None:
    events = list(state["events"].get(run_id) or [])
    events.append(
        {
            "id": message_id("event"),
            "runId": run_id,
            "event": event_type,
            "phase": phase,
            "message": message,
            "createdAt": utc_now(),
        }
    )
    state["events"][run_id] = events


def events_for_runs(state: dict[str, Any], run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    return {run_id: list(state["events"].get(run_id) or []) for run_id in run_ids if run_id}


def issue_thread_id(issue_id: str, *, project_id: str = "", tenant_id: str = "") -> str:
    scope = "-".join(part for part in [tenant_id, project_id, issue_id] if part)
    return safe_id(f"issue-{scope or issue_id}")


def wiki_thread_id(page_id: str, selected_text: str, selection_anchor: str = "") -> str:
    return safe_id(f"wiki-{page_id}-{text_hash(thread_identity_text(selected_text, selection_anchor))[:12]}")


def thread_identity_text(selected_text: str, selection_anchor: str) -> str:
    return f"{selected_text.strip()}\nanchor:{selection_anchor.strip()}"


def next_run_id(state: dict[str, Any]) -> str:
    numbers = [sequence_from_id(str(run.get("id") or "")) for run in state["runs"].values() if isinstance(run, dict)]
    return f"ARUN-{max(numbers or [0]) + 1}"


def sequence_from_id(value: str) -> int:
    match = re.search(r"(\d+)$", value)
    return int(match.group(1)) if match else 0


def message_id(prefix: str) -> str:
    return f"{prefix}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"


def text_hash(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value.strip())
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


def safe_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-")
    return cleaned or "agent-run"


def unique_list(items: list[Any]) -> list[Any]:
    result: list[Any] = []
    for item in items:
        if item not in result:
            result.append(item)
    return result


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
