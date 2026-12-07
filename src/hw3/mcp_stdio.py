"""Newline-delimited JSON-RPC framing used by the HW3 MCP stdio transport."""

from __future__ import annotations

import json
from typing import Any, TextIO


def write_message(stream: TextIO, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def read_message(stream: TextIO) -> dict[str, Any] | None:
    while True:
        line = stream.readline()
        if line == "":
            return None
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
