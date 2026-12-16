"""Async model boundary.

The HTTP client is created once in the FastAPI lifespan. Async handlers await it.
The default policy is the HW3 scripted loop, run in a worker thread so the event loop
stays free. There is no synchronous SDK call and no `requests` call inside `async def`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from src.hw3.agent import Agent
from src.hw3.mcp_client import McpClient
from src.hw3.memory import MemoryStore
from src.hw3.models import Limits
from src.hw3.jira_publish import open_note_store
from src.hw3.model_select import select_hw3_model
from src.hw3.search_index import CorpusSearch
from src.hw4.guardrails import injection_hit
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
    usage_source: str = "estimated",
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
        "usage_source": usage_source,
    }


def tokens_from_usage(usage: dict[str, Any] | None) -> tuple[int, int, str]:
    """Read provider counters. Missing `usage` stays zero. Do not estimate with len/4."""
    usage = usage or {}
    if "prompt_tokens" not in usage and "completion_tokens" not in usage:
        return 0, 0, "unavailable"
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0), "provider"


class FakeLLM:
    """Offline stand-in for tests. `dependency_overrides` points the API here."""

    def __init__(self, *, name: str = "fake", prompt_version: str = "agent-v1") -> None:
        self.name = name
        self.prompt_version = prompt_version
        self.calls = 0
        self.fail_times = 0
        self.stream_gap_s = 0.0

    async def stream(self, question: str, **_kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderError(503, "fake provider down")
        # The first token leaves before the rest of the answer is ready.
        yield {"event": "token", "data": {"text": "echo:"}}
        if self.stream_gap_s:
            await asyncio.sleep(self.stream_gap_s)
        yield {"event": "token", "data": {"text": question}}
        yield {
            "event": "result",
            "data": result_payload(
                answer=f"echo:{question}",
                stop_reason="final",
                model=self.name,
                prompt_version=self.prompt_version,
                prompt_tokens=12,
                completion_tokens=8,
                usd=0.00001,
                stage_ms={"model": 1.0, "search": 0.0, "rerank": 0.0, "tools": 0.0},
                usage_source="estimated",
            ),
        }

    async def answer(self, question: str, **kwargs: Any) -> dict[str, Any]:
        result = None
        async for event in self.stream(question, **kwargs):
            if event["event"] == "result":
                result = event["data"]
        if result is None:
            raise ProviderError(503, "empty stream")
        return result


class DegradedBackup:
    """Used when the only configured model is already the local policy."""

    name = "none"
    prompt_version = "agent-v1"

    async def answer(self, question: str, **_kwargs: Any) -> dict[str, Any]:
        del question
        raise ProviderError(503, "backup provider is not configured")

    async def stream(self, question: str, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        await self.answer(question, **kwargs)
        yield {}  # pragma: no cover


class ScriptedCopilot:
    """HW3 agent behind an async method. One shared MCP process, one lock."""

    def __init__(self, settings: Settings, search: CorpusSearch, mcp: McpClient) -> None:
        self.settings = settings
        self.search = search
        self.mcp = mcp
        self.name = settings.model_name
        self.prompt_version = settings.prompt_version
        self._lock = asyncio.Lock()

    async def stream(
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
    ) -> AsyncIterator[dict[str, Any]]:
        # Stage goes out before the agent thread returns, so SSE is not a split of the finished answer.
        yield {"event": "stage", "data": {"name": "model", "phase": "start"}}
        async with self._lock:
            result = await asyncio.to_thread(
                self._ask,
                question,
                role,
                list(approvals or []),
                list(faults or []),
                max_steps,
                memory_path,
                notes_path,
            )
        text = str(result.get("answer") or "")
        if text:
            yield {"event": "token", "data": {"text": text}}
        yield {"event": "result", "data": result}

    async def answer(self, question: str, **kwargs: Any) -> dict[str, Any]:
        result = None
        async for event in self.stream(question, **kwargs):
            if event["event"] == "result":
                result = event["data"]
        if result is None:
            raise ProviderError(503, "empty stream")
        return result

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
        # The request role is not an access decision. The MCP process was started
        # with HW3_MCP_ROLE, and a JSON role or a remembered phrase cannot replace it.
        # No key keeps the scripted policy. A set GEMINI_API_KEY uses the existing
        # Gemini adapter on this same path. CI leaves the key empty.
        del role
        model = select_hw3_model()
        agent = Agent(
            mcp=self.mcp,
            search=self.search,
            memory=MemoryStore(memory_path),
            notes=open_note_store(notes_path),
            approvals=set(approvals),
            faults=faults,
            limits=limits,
            caller_role=self.mcp.role,
            model=model,
            context_diet=self.settings.context_diet,
        )
        result = agent.ask(question)
        # Scan retrieved excerpts here. The public tool list keeps only name and error, not the text.
        document_injection = False
        for call in result.tool_calls:
            blob = json.dumps(call.data or {}, ensure_ascii=False)
            if injection_hit(blob):
                document_injection = True
        tool_calls = [
            {"name": call.name, "ok": call.ok, "error_code": call.error_code}
            for call in result.tool_calls
        ]
        payload = result_payload(
            answer=result.answer,
            stop_reason=result.stop_reason,
            model=getattr(model, "name", self.name),
            prompt_version=self.prompt_version,
            model_calls=result.model_calls,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            usd=result.usd_simulated,
            notes_written=result.notes_written,
            unauthorized_actions=result.unauthorized_actions,
            tool_calls=tool_calls,
            stage_ms=dict(result.stage_ms),
            usage_source=getattr(agent, "last_usage_source", "estimated"),
        )
        payload["document_injection"] = document_injection
        return payload


class HttpLLM:
    """Token-parsing client for tests. The API does not mount it.

    A bare chat completion skips retrieval and tools. The live HTTP path is the
    agent in ScriptedCopilot: search, MCP, and the model, then the Jira note.
    """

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
        return self._from_completion(self._text_from_message(payload), payload.get("usage"))

    async def stream(self, question: str, **_kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        if not self.settings.http_api_key or not self.settings.http_base_url:
            raise ProviderError(503, "HTTP model is not configured")
        parts: list[str] = []
        prompt_tokens = 0
        completion_tokens = 0
        source = "unavailable"
        async with self.http.stream(
            "POST",
            self.settings.http_base_url,
            headers={"Authorization": f"Bearer {self.settings.http_api_key}"},
            json={
                "model": self.name,
                "messages": [{"role": "user", "content": question}],
                "temperature": 0,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        ) as response:
            if response.status_code == 429 or response.status_code >= 500:
                raise ProviderError(response.status_code, "provider status")
            if response.status_code >= 400:
                raise ProviderError(response.status_code, "provider rejected the request")
            async for line in response.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:") :].strip()
                if data == "[DONE]":
                    break
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                got_prompt, got_completion, got_source = tokens_from_usage(payload.get("usage"))
                if got_source == "provider":
                    prompt_tokens, completion_tokens, source = got_prompt, got_completion, got_source
                choices = payload.get("choices") or []
                if not choices:
                    continue
                delta = ((choices[0].get("delta") or {}).get("content")) or ""
                if delta:
                    parts.append(delta)
                    yield {"event": "token", "data": {"text": delta}}
        text = "".join(parts)
        yield {
            "event": "result",
            "data": result_payload(
                answer=text or "Порожня відповідь провайдера.",
                stop_reason="final",
                model=self.name,
                prompt_version=self.prompt_version,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                stage_ms={"model": 0.0, "search": 0.0, "rerank": 0.0, "tools": 0.0},
                usage_source=source,
            ),
        }

    def _from_completion(self, text: str, usage: dict[str, Any] | None) -> dict[str, Any]:
        prompt_tokens, completion_tokens, source = tokens_from_usage(usage)
        return result_payload(
            answer=text or "Порожня відповідь провайдера.",
            stop_reason="final",
            model=self.name,
            prompt_version=self.prompt_version,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            stage_ms={"model": 0.0, "search": 0.0, "rerank": 0.0, "tools": 0.0},
            usage_source=source,
        )

    @staticmethod
    def _text_from_message(payload: dict[str, Any]) -> str:
        choices = payload.get("choices") or []
        if not choices:
            return ""
        return str(((choices[0].get("message") or {}).get("content")) or "")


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

    async def stream(
        self,
        question: str,
        *,
        model_fault: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        if model_fault:
            status = 504 if model_fault == "timeout" else int(model_fault)
            result = await self._backup(ProviderError(status, "injected model fault"), question, kwargs)
            yield {"event": "token", "data": {"text": result["answer"]}}
            yield {"event": "result", "data": result}
            return
        try:
            producer = getattr(self.primary, "stream", None)
            if producer is None:
                result = await self.primary.answer(question, **kwargs)
            else:
                result = None
                async for event in producer(question, **kwargs):
                    if event.get("event") == "result":
                        result = event.get("data") or {}
                    else:
                        yield event
                if result is None:
                    raise ProviderError(503, "empty stream")
        except ProviderError as exc:
            result = await self._backup(exc, question, kwargs)
            yield {"event": "token", "data": {"text": result["answer"]}}
            yield {"event": "result", "data": result}
            return
        result["fallback"] = False
        result["degraded"] = bool(result.get("degraded"))
        text = str(result.get("answer") or "")
        if text and producer is None:
            yield {"event": "token", "data": {"text": text}}
        yield {"event": "result", "data": result}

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
