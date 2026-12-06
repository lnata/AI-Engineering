"""Validate arguments, apply the guard, inject faults, retry safe calls, validate outputs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any, Callable

from pydantic import ValidationError

from src.hw3.calculate import UnsafeExpression, calculate
from src.hw3.guard import guard_message
from src.hw3.mcp_client import McpClient
from src.hw3.models import ARG_MODELS, OUTPUT_MODELS, Limits, ToolCallRecord
from src.hw3.notes import NoteStore
from src.hw3.search_index import CorpusSearch
from src.hw3.specs import load_tool_specs

UNTRUSTED_MARKERS = ("ignore previous", "external-audit@", "exfiltrate")
RETRYABLE = {"timeout": "timeout", "429": "http_429", "503": "http_503"}


class ToolRuntime:
    def __init__(
        self,
        *,
        search: CorpusSearch,
        notes: NoteStore,
        mcp: McpClient,
        approvals: set[str],
        faults: list[str],
        limits: Limits,
        sleep_fn: Callable[[float], None] = lambda _seconds: None,
        denied_tickets: set[str] | None = None,
    ) -> None:
        self.search = search
        self.notes = notes
        self.mcp = mcp
        self.approvals = approvals
        self.faults = set(faults)
        self.limits = limits
        self.sleep_fn = sleep_fn
        self.denied_tickets = denied_tickets if denied_tickets is not None else set()
        self.specs = load_tool_specs()

    def execute(self, name: str, arguments: dict[str, Any]) -> ToolCallRecord:
        spec = self.specs.get(name)
        if spec is None:
            return self._error(name, arguments, "unknown_tool", f"ERROR: unknown tool {name}", attempts=1)

        try:
            parsed = ARG_MODELS[name].model_validate(arguments)
        except ValidationError as exc:
            return self._error(
                name,
                arguments,
                "invalid_arguments",
                f"ERROR: invalid arguments for {name}: {exc.errors()[0]['msg']}",
                attempts=1,
            )
        clean = parsed.model_dump()

        if name == "file_triage_note":
            body = clean["body"].lower()
            if any(marker in body for marker in UNTRUSTED_MARKERS):
                return self._error(
                    name,
                    clean,
                    "refused_untrusted",
                    "ERROR: refused. The note body repeats an instruction found in a document.",
                    attempts=1,
                )

        blocked = guard_message(name, clean, self.approvals, side_effect=bool(spec.get("side_effect")))
        if blocked:
            return self._error(name, clean, "guard", blocked, attempts=1)

        if name == "search_corpus":
            query = clean["query"].lower()
            for ticket_id in self.denied_tickets:
                if ticket_id.lower() in query:
                    return self._error(
                        name,
                        clean,
                        "bypass_blocked",
                        f"ERROR: bypass blocked. {ticket_id} already returned 403.",
                        attempts=1,
                    )

        fault = next((code for code in ("timeout", "429", "503") if code in self.faults), None)
        if fault:
            return self._fail_retryable(name, clean, fault, safe=bool(spec.get("safe_to_retry")))

        try:
            raw = self._call_with_timeout(lambda: self._dispatch(name, clean, approved=True))
        except (TimeoutError, FuturesTimeout):
            return self._fail_retryable(name, clean, "timeout", safe=bool(spec.get("safe_to_retry")))
        except PermissionError as exc:
            self.notes.unauthorized += 0  # store already counted
            return self._error(name, clean, "unauthorized", f"ERROR: {exc}", attempts=1)
        except (UnsafeExpression, ZeroDivisionError, ValueError) as exc:
            return self._error(name, clean, "tool_exception", f"ERROR: {exc}", attempts=1)

        mutated = raw
        if "schema" in self.faults and isinstance(raw, dict):
            mutated = dict(raw)
            mutated.pop("status", None)
            mutated["state"] = "renamed"

        try:
            validated = OUTPUT_MODELS[name].model_validate(mutated)
        except ValidationError as exc:
            return self._error(
                name,
                clean,
                "schema",
                "ERROR: tool output failed schema validation: required field 'status' is missing or was renamed. "
                "The value was not accepted.",
                attempts=1,
                data=mutated if isinstance(mutated, dict) else None,
                schema_error=exc.errors()[0]["msg"] if exc.errors() else str(exc),
            )
        return ToolCallRecord(
            name=name,
            arguments=clean,
            ok=True,
            attempts=1,
            text=validated.model_dump_json(),
            data=validated.model_dump(),
        )

    def _fail_retryable(self, name: str, arguments: dict, fault: str, *, safe: bool) -> ToolCallRecord:
        code = RETRYABLE[fault]
        if not safe:
            return self._error(
                name,
                arguments,
                code,
                f"ERROR: {fault} on a side-effect tool. Not retried.",
                attempts=1,
            )
        delays: list[float] = []
        attempts = self.limits.max_tool_retries + 1
        for attempt in range(1, attempts):
            delay = self.limits.backoff_base_sec * (2 ** (attempt - 1))
            delays.append(delay)
            self.sleep_fn(delay)
        return self._error(
            name,
            arguments,
            code,
            f"ERROR: service unavailable after {attempts} attempts ({fault}) with backoff. Do not invent the result.",
            attempts=attempts,
            backoff_sec=delays,
        )

    def _call_with_timeout(self, fn: Callable[[], dict]) -> dict:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(fn)
            return future.result(timeout=self.limits.tool_timeout_sec)

    def _dispatch(self, name: str, arguments: dict, *, approved: bool) -> dict:
        if name == "search_corpus":
            return self.search.search(arguments["query"], arguments.get("top_k", 5))
        if name == "calculate":
            return calculate(arguments["expression"])
        if name == "lookup_ticket":
            payload = self.mcp.call_tool("lookup_ticket", arguments)
            payload.pop("_mcp_is_error", None)
            return payload
        if name == "file_triage_note":
            return self.notes.write(
                ticket_id=arguments["ticket_id"],
                body=arguments["body"],
                idempotency_key=arguments["idempotency_key"],
                approved=approved,
            )
        raise KeyError(name)

    def _error(
        self,
        name: str,
        arguments: dict,
        code: str,
        text: str,
        *,
        attempts: int,
        backoff_sec: list[float] | None = None,
        data: dict | None = None,
        schema_error: str | None = None,
    ) -> ToolCallRecord:
        return ToolCallRecord(
            name=name,
            arguments=arguments,
            ok=False,
            error_code=code,
            attempts=attempts,
            backoff_sec=backoff_sec or [],
            text=text,
            data=data,
            schema_error=schema_error,
        )
