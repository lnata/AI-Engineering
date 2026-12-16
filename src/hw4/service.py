"""One request: key already checked, then limit, budget, guardrails, cache, model."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from src.config import ROOT
from src.hw4.guardrails import REFUSAL, injection_hit, mask_pii, scrub_output
from src.hw4.llm import ProviderError
from src.hw4.settings import INPUT_USD_PER_MTOK, OUTPUT_USD_PER_MTOK, Settings
from src.hw4.store import (
    add_budget,
    budget_allows,
    cache_get,
    cache_key,
    cache_set,
    key_hash,
    take_rate_limit,
)


logger = logging.getLogger("hw4.alerts")
DEFAULT_TRACE_PATH = ROOT / "output" / "traces.jsonl"
DEFAULT_ALERT_PATH = ROOT / "output" / "alerts.jsonl"


class LimitRejected(Exception):
    def __init__(self, retry_after: int, reason: str) -> None:
        super().__init__(reason)
        self.retry_after = retry_after
        self.reason = reason


def _stages_from(stage_ms: dict[str, float], extra: list[tuple[str, float]]) -> list[dict[str, Any]]:
    rows = [{"name": name, "ms": round(ms, 3)} for name, ms in extra]
    for name in ("search", "rerank", "model", "tools"):
        rows.append({"name": name, "ms": round(float(stage_ms.get(name, 0.0)), 3)})
    return rows


def _public_body(
    *,
    trace_id: str,
    result: dict[str, Any],
    stages: list[dict[str, Any]],
    cached: bool,
    guardrail: str | None,
    embedding_tokens: int,
) -> dict[str, Any]:
    prompt_tokens = 0 if cached else int(result.get("prompt_tokens") or 0)
    completion_tokens = 0 if cached else int(result.get("completion_tokens") or 0)
    usd = 0.0 if cached else float(result.get("usd") or 0.0)
    return {
        "trace_id": trace_id,
        "answer": result["answer"],
        "stop_reason": result.get("stop_reason") or "final",
        "model": result.get("model") or "",
        "prompt_version": result.get("prompt_version") or "",
        "cached": cached,
        "degraded": bool(result.get("degraded")),
        "fallback": bool(result.get("fallback")),
        "guardrail": guardrail,
        "notes_written": int(result.get("notes_written") or 0),
        "unauthorized_actions": int(result.get("unauthorized_actions") or 0),
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "embedding_tokens": 0 if cached else embedding_tokens,
            "usd": round(usd, 8),
            "source": "cache" if cached else str(result.get("usage_source") or "estimated"),
        },
        "stages": stages,
    }


def _cacheable(result: dict[str, Any], *, pii: bool, approvals: list[str], nocache: bool) -> bool:
    if pii or approvals or nocache:
        return False
    if result.get("degraded") or result.get("fallback"):
        return False
    if result.get("stop_reason") != "final":
        return False
    if any(not call.get("ok") for call in result.get("tool_calls") or []):
        return False
    return True


class Gateway:
    def __init__(
        self,
        settings: Settings,
        redis: Any,
        llm: Any,
        runtime_dir: Path,
        trace_path: Path | None = None,
        alert_path: Path | None = None,
    ) -> None:
        self.settings = settings
        self.redis = redis
        self.llm = llm
        self.runtime_dir = runtime_dir
        self.trace_path = trace_path or DEFAULT_TRACE_PATH
        self.alert_path = alert_path or DEFAULT_ALERT_PATH
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.logs: list[str] = []
        self.traces: list[dict[str, Any]] = []
        self.alerts: list[dict[str, Any]] = []
        self.block_times: dict[str, list[tuple[float, str]]] = {}
        self.metrics: dict[str, Any] = {
            "requests": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "http_429": 0,
            "provider_429": 0,
            "provider_5xx": 0,
            "guardrail_blocks": 0,
            "abstain": 0,
            "budget_tokens": 0,
            "e2e_ms": [],
            "ttft_ms": [],
        }

    def _log(self, text: str) -> None:
        masked, _pii = mask_pii(text)
        self.logs.append(masked)

    def _append_jsonl(self, path: Path, row: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _remember_block(self, api_key: str, trace_id: str) -> None:
        now = time.time()
        bucket = self.block_times.setdefault(key_hash(api_key), [])
        bucket.append((now, trace_id))
        window = self.settings.alert_window_sec
        fresh = [(stamp, item) for stamp, item in bucket if now - stamp <= window]
        self.block_times[key_hash(api_key)] = fresh
        self.metrics["guardrail_blocks"] += 1
        if len(fresh) >= self.settings.alert_block_threshold:
            alert = {
                "condition": "prompt_injection_blocks",
                "count": len(fresh),
                "window_sec": window,
                "api_key_hash": key_hash(api_key),
                "trace_ids": [item for _stamp, item in fresh],
                "action": (
                    "Відкрити trace_id, не послаблювати guard. "
                    "Якщо інструкція в документі корпусу, прибрати її з джерела. "
                    "Якщо її шле клієнт, відкликати ключ."
                ),
            }
            if not self.alerts or self.alerts[-1].get("trace_ids") != alert["trace_ids"]:
                self.alerts.append(alert)
                self._append_jsonl(self.alert_path, alert)
                self._log(f"ALERT {alert['condition']} count={alert['count']}")
                logger.warning(
                    "ALERT %s count=%s window_sec=%s action=%s trace_ids=%s",
                    alert["condition"],
                    alert["count"],
                    alert["window_sec"],
                    alert["action"],
                    ",".join(alert["trace_ids"]),
                )

    async def ask(
        self,
        *,
        api_key: str,
        question: str,
        role: str,
        approvals: list[str],
        faults: list[str],
        max_steps: int | None,
        model_fault: str | None,
        nocache: bool,
        meter_budget: bool = True,
        enforce_limits: bool = True,
    ) -> dict[str, Any]:
        final = None
        async for event in self.stream(
            api_key=api_key,
            question=question,
            role=role,
            approvals=approvals,
            faults=faults,
            max_steps=max_steps,
            model_fault=model_fault,
            nocache=nocache,
            meter_budget=meter_budget,
            enforce_limits=enforce_limits,
        ):
            if event["event"] == "done":
                final = event["data"]
        if final is None:
            raise RuntimeError("ask stream ended without a body")
        return final

    async def stream(
        self,
        *,
        api_key: str,
        question: str,
        role: str,
        approvals: list[str],
        faults: list[str],
        max_steps: int | None,
        model_fault: str | None,
        nocache: bool,
        meter_budget: bool = True,
        enforce_limits: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        started = time.perf_counter()
        ttft_at: float | None = None

        def mark() -> float:
            nonlocal ttft_at
            if ttft_at is None:
                ttft_at = time.perf_counter()
            return ttft_at

        self.metrics["requests"] += 1
        trace_id = uuid.uuid4().hex
        masked_question, pii = mask_pii(question)
        self._log(f"request {trace_id} {masked_question}")
        # First event is a stage, before the model call returns.
        mark()
        yield {"event": "stage", "data": {"name": "guardrails", "phase": "start"}}

        guard_started = time.perf_counter()
        blocked = injection_hit(question) or injection_hit(masked_question)
        guard_ms = (time.perf_counter() - guard_started) * 1000

        if enforce_limits:
            allowed, retry_after = await take_rate_limit(
                self.redis, api_key, self.settings.rate_limit_per_minute
            )
            if not allowed:
                self.metrics["http_429"] += 1
                raise LimitRejected(retry_after, "rate")

        if meter_budget:
            budget_ok, budget_retry, _spent = await budget_allows(
                self.redis, api_key, self.settings.daily_token_budget
            )
            if not budget_ok:
                self.metrics["http_429"] += 1
                raise LimitRejected(budget_retry, "budget")

        model_name = getattr(self.llm, "name", self.settings.model_name)
        prompt_version = getattr(self.llm, "prompt_version", self.settings.prompt_version)
        redis_key = cache_key(
            question=masked_question,
            model=model_name,
            prompt_version=prompt_version,
            role=role,
            context_diet=self.settings.context_diet,
        )

        if blocked:
            self._remember_block(api_key, trace_id)
            body = self._finish(
                trace_id=trace_id,
                result={
                    "answer": REFUSAL,
                    "stop_reason": "final",
                    "model": model_name,
                    "prompt_version": prompt_version,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "usd": 0.0,
                    "notes_written": 0,
                    "unauthorized_actions": 0,
                    "tool_calls": [],
                    "stage_ms": {},
                    "degraded": False,
                    "fallback": False,
                    "abstain": False,
                },
                extra=[("guardrails", guard_ms)],
                cached=False,
                guardrail="prompt_injection",
                embedding_tokens=0,
                started=started,
                ttft=mark(),
                masked_question=masked_question,
            )
            yield {"event": "token", "data": {"text": body["answer"]}}
            yield {"event": "done", "data": body}
            return

        cache_started = time.perf_counter()
        cached_body = None
        if not pii and not approvals and not nocache and not faults and not model_fault:
            cached_body = await cache_get(self.redis, redis_key)
        cache_ms = (time.perf_counter() - cache_started) * 1000
        if cached_body is not None:
            self.metrics["cache_hits"] += 1
            cached_body = dict(cached_body)
            cached_body["cached"] = True
            cached_body["trace_id"] = trace_id
            cached_body["usage"] = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "embedding_tokens": 0,
                "usd": 0.0,
                "source": "cache",
            }
            self._record_trace(cached_body, masked_question, started, mark())
            self._log(f"response {trace_id} cached {cached_body['answer']}")
            yield {"event": "token", "data": {"text": cached_body["answer"]}}
            yield {"event": "done", "data": cached_body}
            return

        self.metrics["cache_misses"] += 1
        owner = key_hash(api_key)
        memory_path = self.runtime_dir / f"memory-{owner}.json"
        notes_path = self.runtime_dir / f"notes-{owner}.json"
        reserved = 0
        if meter_budget:
            spent = await add_budget(self.redis, api_key, 1)
            reserved = 1
            self.metrics["budget_tokens"] = spent
        result: dict[str, Any] | None = None
        try:
            async for piece in self._llm_events(
                masked_question,
                role=role,
                approvals=approvals,
                faults=faults,
                max_steps=max_steps,
                model_fault=model_fault,
                memory_path=memory_path,
                notes_path=notes_path,
            ):
                if piece.get("event") == "result":
                    result = piece.get("data") or {}
                else:
                    mark()
                    yield piece
        except ProviderError:
            result = None
        if result is None:
            self.metrics["provider_5xx"] += 1
            result = {
                "answer": "Провайдер моделі недоступний. Спробуйте пізніше.",
                "stop_reason": "fallback",
                "model": model_name,
                "prompt_version": prompt_version,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usd": 0.0,
                "usage_source": "unavailable",
                "notes_written": 0,
                "unauthorized_actions": 0,
                "tool_calls": [],
                "stage_ms": {},
                "degraded": True,
                "fallback": True,
                "abstain": True,
            }

        if model_fault == "429" or any(call.get("error_code") == "http_429" for call in result.get("tool_calls") or []):
            self.metrics["provider_429"] += 1
        if result.get("degraded") or (model_fault and model_fault not in {"429", "timeout"}):
            self.metrics["provider_5xx"] += 1
        if result.get("abstain"):
            self.metrics["abstain"] += 1

        result["answer"] = scrub_output(str(result.get("answer") or ""))
        doc_injection = any(
            injection_hit(str(call.get("error_code") or "")) or injection_hit(str(call.get("name") or ""))
            for call in result.get("tool_calls") or []
        )
        # The agent trace keeps excerpts out of this summary. Scan the answer and the refusal path.
        answer_cf = result["answer"].casefold()
        if result.get("document_injection"):
            doc_injection = True
        if injection_hit(result["answer"]) or "всередині документа" in answer_cf:
            doc_injection = True
        guardrail = "document_injection" if doc_injection else None
        if result.get("notes_written"):
            # A document cannot be the reason a note exists. The HW3 guard already blocks that.
            pass

        embedding_tokens = max(1, len(masked_question) // 4)
        body = self._finish(
            trace_id=trace_id,
            result=result,
            extra=[("guardrails", guard_ms), ("cache", cache_ms)],
            cached=False,
            guardrail=guardrail,
            embedding_tokens=embedding_tokens,
            started=started,
            ttft=mark(),
            masked_question=masked_question,
        )
        tokens = body["usage"]["prompt_tokens"] + body["usage"]["completion_tokens"]
        if meter_budget and tokens > reserved:
            spent = await add_budget(self.redis, api_key, tokens - reserved)
            self.metrics["budget_tokens"] = spent
        if _cacheable(result, pii=pii, approvals=approvals, nocache=nocache):
            stored = dict(body)
            stored["cached"] = False
            await cache_set(self.redis, redis_key, stored, self.settings.cache_ttl_sec)
        yield {"event": "done", "data": body}

    async def _llm_events(self, question: str, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        producer = getattr(self.llm, "stream", None)
        if producer is None:
            result = await self.llm.answer(question, **kwargs)
            text = str(result.get("answer") or "")
            if text:
                yield {"event": "token", "data": {"text": text}}
            yield {"event": "result", "data": result}
            return
        async for event in producer(question, **kwargs):
            yield event

    def _finish(
        self,
        *,
        trace_id: str,
        result: dict[str, Any],
        extra: list[tuple[str, float]],
        cached: bool,
        guardrail: str | None,
        embedding_tokens: int,
        started: float,
        ttft: float,
        masked_question: str,
    ) -> dict[str, Any]:
        body = _public_body(
            trace_id=trace_id,
            result=result,
            stages=_stages_from(result.get("stage_ms") or {}, extra),
            cached=cached,
            guardrail=guardrail,
            embedding_tokens=embedding_tokens,
        )
        # Price check: local hash embeddings and the RRF reorder are $0.
        # Model tokens use the HW3 gpt-4o-mini tariff. The agent already stored `usd`.
        if not cached and body["usage"]["usd"] == 0.0 and (
            body["usage"]["prompt_tokens"] or body["usage"]["completion_tokens"]
        ):
            body["usage"]["usd"] = round(
                (
                    body["usage"]["prompt_tokens"] * INPUT_USD_PER_MTOK
                    + body["usage"]["completion_tokens"] * OUTPUT_USD_PER_MTOK
                )
                / 1_000_000,
                8,
            )
        tools = [str(call.get("name")) for call in (result.get("tool_calls") or []) if call.get("name")]
        self._record_trace(body, masked_question, started, ttft, tools)
        self._log(f"response {trace_id} {body['answer']}")
        return body

    def _record_trace(
        self,
        body: dict[str, Any],
        masked_question: str,
        started: float,
        ttft: float,
        tools: list[str] | None = None,
    ) -> None:
        e2e_ms = (time.perf_counter() - started) * 1000
        ttft_ms = (ttft - started) * 1000
        self.metrics["e2e_ms"].append(e2e_ms)
        self.metrics["ttft_ms"].append(ttft_ms)
        question_masked, _ = mask_pii(masked_question)
        answer_masked, _ = mask_pii(body["answer"])
        trace = {
            "trace_id": body["trace_id"],
            "question": question_masked,
            "answer": answer_masked,
            "stages": body["stages"],
            "tokens": body["usage"],
            "usd": body["usage"]["usd"],
            "cached": body["cached"],
            "degraded": body["degraded"],
            "fallback": body["fallback"],
            "guardrail": body["guardrail"],
            "ttft_ms": round(ttft_ms, 3),
            "e2e_ms": round(e2e_ms, 3),
            "notes_written": body["notes_written"],
            "unauthorized_actions": body["unauthorized_actions"],
            "tools": list(tools or []),
        }
        # Second pass: a tool excerpt that slipped into the answer is masked before the log line.
        blob_question, _ = mask_pii(trace["question"])
        blob_answer, _ = mask_pii(trace["answer"])
        trace["question"] = blob_question
        trace["answer"] = blob_answer
        self.traces.append(trace)
        self._append_jsonl(self.trace_path, trace)

    def metrics_snapshot(self, queue_depth: int = 0) -> dict[str, Any]:
        def percentile(values: list[float], pct: float) -> float | None:
            if not values:
                return None
            ordered = sorted(values)
            index = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
            return round(ordered[index], 3)

        e2e = list(self.metrics["e2e_ms"])
        ttft = list(self.metrics["ttft_ms"])
        requests = int(self.metrics["requests"])
        abstain = int(self.metrics["abstain"])
        return {
            "latency": {
                "ttft_ms_p50": percentile(ttft, 50),
                "e2e_ms_p50": percentile(e2e, 50),
                "e2e_ms_p99": percentile(e2e, 99),
                "samples": len(e2e),
            },
            "traffic": {"requests": requests, "cache_hits": self.metrics["cache_hits"]},
            "errors": {
                "provider_429": self.metrics["provider_429"],
                "provider_5xx": self.metrics["provider_5xx"],
                "http_429": self.metrics["http_429"],
                "guardrail_blocks": self.metrics["guardrail_blocks"],
                "abstain": abstain,
                "abstain_share": round(abstain / requests, 4) if requests else 0.0,
            },
            "saturation": {
                "rate_limit_per_minute": self.settings.rate_limit_per_minute,
                "daily_token_budget": self.settings.daily_token_budget,
                "budget_tokens_used": self.metrics["budget_tokens"],
                "queue_depth": queue_depth,
                "http_429": self.metrics["http_429"],
            },
            "alerts": list(self.alerts),
        }
