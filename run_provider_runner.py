#!/usr/bin/env python3
"""Run local provider CLIs for Dockerized Life OS services.

The runner intentionally stays on the host machine so subscription-auth CLIs
such as Codex and Claude Code do not need to be copied into containers.
"""

from __future__ import annotations

import argparse
import json
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from life_os_core.agent_bridge import codex_timeout_seconds, normalize_sandbox, run_codex_cli_prompt


MAX_PROMPT_BYTES = 750_000


def default_repo_root() -> Path:
    path = Path(__file__).resolve()
    return path.parents[2] if len(path.parents) > 2 else Path.cwd()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the Life OS host provider runner")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument(
        "--repo-root",
        default=str(default_repo_root()),
        help="Allowed Life OS repository root for provider execution.",
    )
    parser.add_argument(
        "--allowed-root",
        action="append",
        default=[],
        help="Additional allowed execution root. Repeat for multiple roots.",
    )
    args = parser.parse_args()
    allowed_roots = [Path(args.repo_root).resolve()]
    allowed_roots.extend(Path(value).expanduser().resolve() for value in args.allowed_root)

    class Handler(ProviderRunnerHandler):
        roots = allowed_roots

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Life OS provider runner running at http://{args.host}:{args.port}")
    print("Allowed roots:")
    for root in allowed_roots:
        print(f"- {root}")
    server.serve_forever()
    return 0


class ProviderRunnerHandler(BaseHTTPRequestHandler):
    roots: list[Path] = []

    def do_GET(self) -> None:
        if self.path in {"/health", "/v1/status"}:
            self._send_json(
                {
                    "ok": True,
                    "providers": {
                        "codex_cli": {"installed": bool(shutil.which("codex")), "executable": shutil.which("codex")},
                        "claude_code": {"installed": bool(shutil.which("claude")), "executable": shutil.which("claude")},
                    },
                    "allowed_roots": [str(root) for root in self.roots],
                }
            )
            return
        self._send_json({"ok": False, "error": "not found"}, status=404)

    def do_POST(self) -> None:
        if self.path != "/v1/codex":
            self._send_json({"ok": False, "error": "not found"}, status=404)
            return
        try:
            payload = self._read_json()
            repo_root = self._resolve_allowed_root(str(payload.get("repo_root") or ""))
            prompt = str(payload.get("prompt") or "")
            if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
                raise ValueError("prompt too large")
            surface = str(payload.get("surface") or "agent").strip() or "agent"
            sandbox = normalize_sandbox(str(payload.get("sandbox") or "read-only"))
            result = run_codex_cli_prompt(
                repo_root,
                surface,
                prompt,
                sandbox=sandbox,
                force_local=True,
                timeout_seconds=payload.get("timeout_seconds"),
            )
            self._send_json({"ok": True, "result": result})
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)

    def _resolve_allowed_root(self, value: str) -> Path:
        requested = Path(value).expanduser().resolve()
        for root in self.roots:
            if requested == root:
                return requested
        raise ValueError(f"repo_root is not allowed: {requested}")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)
        if len(raw) > MAX_PROMPT_BYTES + 10_000:
            raise ValueError("request too large")
        payload = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        return payload

    def _send_json(self, payload: dict[str, Any], *, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}")


if __name__ == "__main__":
    raise SystemExit(main())
