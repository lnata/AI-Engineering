"""MCP client. The agent talks to the ticket catalog only through this stdio session."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from typing import Any

from src.config import ROOT
from src.hw3.mcp_stdio import read_message, write_message


class McpClient:
    def __init__(self, command: list[str] | None = None, *, role: str | None = None) -> None:
        cmd = command or [sys.executable, "-m", "src.hw3.mcp_server"]
        env = os.environ.copy()
        if role:
            env["HW3_MCP_ROLE"] = role
        self.role = role or env.get("HW3_MCP_ROLE", "analytics")
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        self._stderr: list[str] = []
        self._drain = threading.Thread(target=self._read_stderr, daemon=True)
        self._drain.start()
        self._next_id = 0
        self._initialize()

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr.append(line)

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> dict[str, Any] | None:
        assert self.proc.stdin is not None
        self._next_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not notify:
            message["id"] = self._next_id
        if params is not None:
            message["params"] = params
        write_message(self.proc.stdin, message)
        if notify:
            return None
        assert self.proc.stdout is not None
        response = read_message(self.proc.stdout)
        if response is None:
            err = "".join(self._stderr)[-500:]
            raise RuntimeError(f"MCP server closed. stderr: {err}")
        return response

    def _initialize(self) -> None:
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "hw3-agent", "version": "1.0"},
            },
        )
        self._rpc("notifications/initialized", notify=True)

    def list_tools(self) -> list[dict[str, Any]]:
        response = self._rpc("tools/list") or {}
        return list((response.get("result") or {}).get("tools") or [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = self._rpc("tools/call", {"name": name, "arguments": arguments}) or {}
        if "error" in response:
            raise RuntimeError(response["error"].get("message", "mcp error"))
        result = response.get("result") or {}
        content = result.get("content") or []
        text = content[0]["text"] if content else ""
        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError:
            payload = {"status": "not_found", "ticket_id": "", "http_status": 502, "error": text}
        payload["_mcp_is_error"] = bool(result.get("isError"))
        return payload

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
