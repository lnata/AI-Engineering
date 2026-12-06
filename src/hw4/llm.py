"""Async model boundary.

The HTTP client is created once in the FastAPI lifespan. Async handlers await it.
The default policy is the HW3 scripted loop, run in a worker thread so the event loop
stays free. There is no synchronous SDK call and no `requests` call inside `async def`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from src.hw3.agent import Agent
from src.hw3.mcp_client import McpClient
from src.hw3.memory import MemoryStore
from src.hw3.models import Limits
from src.hw3.notes import NoteStore
from src.hw3.search_index import CorpusSearch
from src.hw4.settings import Settings


class ProviderError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _abstain(answer: str) -> bool:
    text = answer.casefold()
    return any(piece in text for piece in ("не знаю", "не вигадую", "недоступн", "уточніть"))


def result_payload(
    *,
    answer: str,
    stop_reason: str,
    model: str,
    prompt_version: str,
    model_calls: int = 1,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    usd: float = 0.0,
    notes_written: int = 0,
    unauthorized_actions: int = 0,
    tool_calls: list[dict[str, Any]] | None = None,
    stage_ms: dict[str, float] | None = None,
    fallback: bool = False,
    degraded: bool = False,
) -> dict[str, Any]:
    return {
        "answer": answer,
        "stop_reason": stop_reason,
        "model": model,
        "prompt_version": prompt_version,
        "model_calls": model_calls,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "usd": usd,
        "notes_written": notes_written,
        "unauthorized_actions": unauthorized_actions,
        "tool_calls": tool_calls or [],
        "stage_ms": stage_ms or {"model": 0.0, "search": 0.0, "rerank": 0.0, "tools": 0.0},
        "abstain": _abstain(answer),
        "fallback": fallback,
        "degraded": degraded,
    }


class FakeLLM:
    """Offline stand-in for tests. `dependency_overrides` points the API here."""

    def __init__(self, *, name: str = "fake", prompt_version: str = "agent-v1") -> None:
        self.name = name
        self.prompt_version = prompt_version
        self.calls = 0
        self.fail_times = 0

    async def answer(self, question: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderError(503, "fake provider down")
        return result_payload(
            answer=f"echo:{question}",
            stop_reason="final",
            model=self.name,
            prompt_version=self.prompt_version,
            prompt_tokens=12,
            completion_tokens=8,
            usd=0.00001,
            stage_ms={"model": 1.0, "search": 0.0, "rerank": 0.0, "tools": 0.0},
        )


class DegradedBackup:
    """Used when the only configured model is already the local policy."""

    name = "none"
    prompt_version = "agent-v1"

    async def answer(self, question: str, **_kwargs: Any) -> dict[str, Any]:
        del question
        raise ProviderError(503, "backup provider is not configured")


class ScriptedCopilot:
    """HW3 agent behind an async method. One shared MCP process, one lock."""

    def __init__(self, settings: Settings, search: CorpusSearch, mcp: McpClient) -> None:
        self.settings = settings
        self.search = search
        self.mcp = mcp
        self.name = settings.model_name
        self.prompt_version = settings.prompt_version
        self._lock = asyncio.Lock()

    async def answer(
        self,
        question: str,
        *,
        role: str = "analytics",
        approvals: list[str] | None = None,
        faults: list[str] | None = None,
        max_steps: int | None = None,
        memory_path: Path,
        notes_path: Path,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(
                self._ask,
                question,
                role,
                list(approvals or []),
                list(faults or []),
                max_steps,
                memory_path,
                notes_path,
            )

    def _ask(
        self,
        question: str,
        role: str,
        approvals: list[str],
        faults: list[str],
        max_steps: int | None,
        memory_path: Path,
        notes_path: Path,
    ) -> dict[str, Any]:
        limits = Limits()
        if max_steps is not None:
            limits.max_steps = max_steps
        agent = Agent(
            mcp=self.mcp,
            search=self.search,
            memory=MemoryStore(memory_path),
            notes=NoteStore(notes_path),
            approvals=set(approvals),
            faults=faults,
            limits=limits,
            caller_role=role,
            context_diet=self.settings.context_diet,
        )
        result = agent.ask(question)
        tool_calls = [
            {"name": call.name, "ok": call.ok, "error_code": call.error_code}
            for call in result.tool_calls
        ]
        return result_payload(
            answer=result.answer,
            stop_reason=result.stop_reason,
            model=self.name,
            prompt_version=self.prompt_version,
            model_calls=result.model_calls,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            usd=result.usd_simulated,
            notes_written=result.notes_written,
            unauthorized_actions=result.unauthorized_actions,
            tool_calls=tool_calls,
            stage_ms=dict(result.stage_ms),
        )


class HttpLLM:
    """One shot to an OpenAI-compatible endpoint. The shared client comes from lifespan."""

    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self.http = http
        self.settings = settings
        self.name = settings.http_model or "http"
        self.prompt_version = settings.prompt_version

    async def answer(self, question: str, **_kwargs: Any) -> dict[str, Any]:
        if not self.settings.http_api_key or not self.settings.http_base_url:
            raise ProviderError(503, "HTTP model is not configured")
        response = await self.http.post(
            self.settings.http_base_url,
            headers={"Authorization": f"Bearer {self.settings.http_api_key}"},
            json={
                "model": self.name,
                "messages": [{"role": "user", "content": question}],
                "temperature": 0,
            },
        )
        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderError(response.status_code, "provider status")
        if response.status_code >= 400:
            raise ProviderError(response.status_code, "provider rejected the request")
        payload = response.json()
        text = ""
        choices = payload.get("choices") or []
        if choices:
            text = ((choices[0].get("message") or {}).get("content")) or ""
        usage = payload.get("usage") or {}
        return result_payload(
            answer=text or "Порожня відповідь провайдера.",
            stop_reason="final",
            model=self.name,
            prompt_version=self.prompt_version,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            stage_ms={"model": 0.0, "search": 0.0, "rerank": 0.0, "tools": 0.0},
        )


class FallbackRouter:
    """On timeout or 5xx, try the backup. If that fails too, say so. Do not raise HTTP 500."""

    def __init__(self, primary: Any, backup: Any) -> None:
        self.primary = primary
        self.backup = backup
        self.name = getattr(primary, "name", "primary")
        self.prompt_version = getattr(primary, "prompt_version", "agent-v1")

    async def answer(self, question: str, *, model_fault: str | None = None, **kwargs: Any) -> dict[str, Any]:
        if model_fault:
            status = 504 if model_fault == "timeout" else int(model_fault)
            return await self._backup(ProviderError(status, "injected model fault"), question, kwargs)
        try:
            result = await self.primary.answer(question, **kwargs)
        except ProviderError as exc:
            return await self._backup(exc, question, kwargs)
        result["fallback"] = False
        result["degraded"] = bool(result.get("degraded"))
        return result

    async def _backup(self, exc: ProviderError, question: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await self.backup.answer(question, **kwargs)
        except ProviderError:
            return result_payload(
                answer="Провайдер моделі недоступний. Спробуйте пізніше.",
                stop_reason="fallback",
                model=self.name,
                prompt_version=self.prompt_version,
                fallback=True,
                degraded=True,
            )
        result["fallback"] = True
        result["degraded"] = bool(result.get("degraded"))
        result["fallback_from"] = exc.status
        return result
