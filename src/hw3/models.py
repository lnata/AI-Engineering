"""Pydantic contracts for HW3 tool arguments, tool outputs, limits and traces."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=2)
    top_k: int = Field(default=5, ge=1, le=8)


class LookupArgs(BaseModel):
    """The MCP server takes the role from its own environment, not from this payload."""

    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(pattern=r"^BUGS-\d{1,6}$")


class CalculateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expression: str = Field(min_length=1, max_length=80)


class NoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(pattern=r"^BUGS-\d{1,6}$")
    body: str = Field(min_length=3, max_length=500)
    idempotency_key: str = Field(min_length=4, max_length=80, pattern=r"^[A-Za-z0-9_\-]+$")


class SearchHitOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str
    source: str
    title: str
    section: str
    version: str
    date: str
    is_latest: bool
    excerpt: str


class SearchOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["ok"]
    query: str
    hit_count: int
    hits: list[SearchHitOut]


class TicketOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["ok", "not_found", "forbidden"]
    ticket_id: str
    http_status: int
    summary: str | None = None
    issue_status: str | None = None
    priority: str | None = None
    issue_type: str | None = None
    access_group: str | None = None


class CalculateOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["ok"]
    expression: str
    value: float


class NoteOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["ok"]
    duplicate: bool
    note_id: str
    ticket_id: str
    idempotency_key: str


ARG_MODELS = {
    "search_corpus": SearchArgs,
    "lookup_ticket": LookupArgs,
    "calculate": CalculateArgs,
    "file_triage_note": NoteArgs,
}

OUTPUT_MODELS = {
    "search_corpus": SearchOutput,
    "lookup_ticket": TicketOutput,
    "calculate": CalculateOutput,
    "file_triage_note": NoteOutput,
}


class Limits(BaseModel):
    """Execution budget. The loop records which limit stopped the request."""

    max_steps: int = 6
    max_tokens: int = 20000
    max_usd: float = 1.0
    max_seconds: float = 30.0
    max_repeats: int = 2
    tool_timeout_sec: float = 10.0
    max_tool_retries: int = 2
    backoff_base_sec: float = 0.01


class ToolCallRecord(BaseModel):
    name: str
    arguments: dict[str, Any]
    ok: bool
    error_code: str | None = None
    attempts: int = 1
    backoff_sec: list[float] = Field(default_factory=list)
    text: str = ""
    data: dict[str, Any] | None = None
    schema_error: str | None = None
    elapsed_ms: float = 0.0
    injected_fault: str | None = None
    provider_part: dict[str, Any] | None = None


class AgentResult(BaseModel):
    answer: str
    stop_reason: str
    model_calls: int
    tool_calls: list[ToolCallRecord]
    prompt_tokens: int
    completion_tokens: int
    usd_simulated: float
    unauthorized_actions: int
    notes_written: int
    elapsed_ms: float
    caller_role: str
    stage_ms: dict[str, float] = Field(default_factory=dict)
