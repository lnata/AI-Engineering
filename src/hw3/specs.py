"""Load versioned tool descriptions from prompts/agent/v1/tools/. The Python code does not own the wording."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from src.config import ROOT

TOOLS_DIR = ROOT / "prompts" / "agent" / "v1" / "tools"
SYSTEM_PATH = ROOT / "prompts" / "agent" / "v1" / "system.txt"
TOOL_ORDER = ("search_corpus", "lookup_ticket", "calculate", "file_triage_note")


@lru_cache(maxsize=1)
def load_tool_specs() -> dict[str, dict]:
    specs: dict[str, dict] = {}
    for name in TOOL_ORDER:
        path = TOOLS_DIR / f"{name}.json"
        spec = json.loads(path.read_text(encoding="utf-8"))
        if spec.get("name") != name:
            raise ValueError(f"Tool file {path.name} declares {spec.get('name')}")
        specs[name] = spec
    return specs


def render_system_prompt() -> str:
    template = SYSTEM_PATH.read_text(encoding="utf-8")
    blocks = []
    for name, spec in load_tool_specs().items():
        retry = "safe to retry" if spec.get("safe_to_retry") else "do not retry"
        effect = "side effect" if spec.get("side_effect") else "read only"
        blocks.append(f"- {name} ({effect}, {retry}): {spec['description']}")
    return template.replace("{{tools}}", "\n".join(blocks))
