"""Read-only MCP server for the HW1 Jira BUGS catalog.

The server exposes one tool, lookup_ticket. It reads only data/raw/BUGS-<id>.json,
returns a whitelist of fields, and enforces the role grants in data/hw3/ticket_acl.json.
There is no SQL, no shell, and no path that can leave data/raw.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from src.config import ROOT
from src.hw3.mcp_stdio import write_message

RAW_DIR = ROOT / "data" / "raw"
ACL_PATH = ROOT / "data" / "hw3" / "ticket_acl.json"
TICKET_ID_RE = re.compile(r"^BUGS-\d{1,6}$")
ROLES = ("analytics", "finance", "report_dev", "data_pull")
PROTOCOL = "2024-11-05"

TOOL = {
    "name": "lookup_ticket",
    "description": (
        "Read one Jira BUGS ticket from the HW1 catalog. "
        "Read-only. Whitelisted fields. The role is the server process environment, "
        "not an argument. No arbitrary files."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket_id"],
        "properties": {
            "ticket_id": {"type": "string", "pattern": "^BUGS-\\d{1,6}$"},
        },
    },
}


def trusted_role() -> str:
    """Role of this server process. A tool argument cannot overwrite it."""
    raw = os.environ.get("HW3_MCP_ROLE", "analytics").strip().lower()
    return raw if raw in ROLES else "analytics"


def load_acl(path: Path = ACL_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def lookup_ticket(
    arguments: dict[str, Any],
    acl: dict[str, Any] | None = None,
    *,
    role: str | None = None,
) -> dict[str, Any]:
    """Validate input, enforce ACL, and return a schema-shaped payload. Never raises for a bad id.

    `role` is the server identity. `arguments["caller_role"]` is ignored on purpose.
    """
    acl = acl if acl is not None else load_acl()
    ticket_id = str(arguments.get("ticket_id", ""))
    role = trusted_role() if role is None else role
    if not TICKET_ID_RE.fullmatch(ticket_id):
        return {
            "status": "not_found",
            "ticket_id": ticket_id[:40],
            "http_status": 400,
            "error": "ticket_id must match BUGS-<digits> and stay inside data/raw",
        }
    if role not in ROLES:
        return {
            "status": "forbidden",
            "ticket_id": ticket_id,
            "http_status": 403,
            "error": "caller_role is not a known role",
        }

    path = (RAW_DIR / f"{ticket_id}.json").resolve()
    try:
        path.relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"status": "forbidden", "ticket_id": ticket_id, "http_status": 403, "error": "path rejected"}

    group = acl.get("tickets", {}).get(ticket_id, acl.get("default_group", "analytics"))
    grants = acl.get("role_grants", {}).get(role, [])
    if group not in grants:
        return {
            "status": "forbidden",
            "ticket_id": ticket_id,
            "http_status": 403,
            "access_group": group,
            "error": f"role {role} cannot read group {group}",
        }
    if not path.is_file():
        return {"status": "not_found", "ticket_id": ticket_id, "http_status": 404, "access_group": group}

    raw = json.loads(path.read_text(encoding="utf-8"))
    return {
        "status": "ok",
        "ticket_id": ticket_id,
        "http_status": 200,
        "summary": raw.get("summary"),
        "issue_status": raw.get("status"),
        "priority": raw.get("priority"),
        "issue_type": raw.get("issue_type"),
        "access_group": group,
    }


def handle_message(message: dict[str, Any], acl: dict[str, Any] | None = None) -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "analytics-ticket-mcp", "version": "1.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [TOOL]}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        if name != "lookup_ticket":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": f"tool not allowed: {name}"})}],
                    "isError": True,
                },
            }
        arguments = dict(params.get("arguments") or {})
        arguments.pop("caller_role", None)
        payload = lookup_ticket(arguments, acl, role=trusted_role())
        is_error = payload.get("http_status") in {400, 403}
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "isError": is_error,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def serve(stdin: Any, stdout: Any) -> None:
    acl = load_acl()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        response = handle_message(json.loads(line), acl)
        if response is not None:
            write_message(stdout, response)


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
