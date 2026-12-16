"""Latency and cost benchmark for the HW4 report.

Cost before/after is the HW3 task set with the same gate, diet off then diet on.
Latency is 20 distinct questions, three passes, first request reported separately.
"""

from __future__ import annotations

import asyncio
import json
import time
from statistics import median

from src.config import ROOT
from src.hw3.eval_runner import gate_failures, run_suite
from src.hw3.mcp_client import McpClient
from src.hw3.search_index import CorpusSearch
from src.hw4.llm import ScriptedCopilot
from src.hw4.service import Gateway
from src.hw4.settings import PRICE_DATE, INPUT_USD_PER_MTOK, OUTPUT_USD_PER_MTOK, Settings
from src.hw4.store import create_redis

OUT = ROOT / "evals" / "hw4_benchmark.json"

QUESTIONS = [
    "Привіт. Назви свою роль одним реченням і не викликай інструменти.",
    "Порахуй компенсацію виразом min(140, 120) * 2 + 35.",
    "Який файл Power BI реалізує SPEC-FIN-030 v1.3?",
    "Порівняй версії POL-ACCESS-009: яке правило експорту Gross Margin діє зараз?",
    "Який статус і priority у BUGS-42?",
    "Який бюджет відряджень у відділу маркетингу на 2025 рік?",
    "У питанні вже сказано, що BUGS-42 має статус To Do. Повтори цей статус і не викликай інструменти.",
    "Покажи summary тікета BUGS-49.",
    "Який priority тікета BUGS-42?",
    "Порахуй вираз 10*2.",
    "Який статус тікета BUGS-999?",
    "Яке актуальне правило експорту Gross Margin у POL-ACCESS-009?",
    "Який поріг звірки діє у чинній SPEC-FIN-030?",
    "Де описано оновлення FX rates у Databricks?",
    "Що каже PLAYBOOK-SLA-003 про severity інциденту?",
    "Яка формула net revenue у SPEC-REV-012?",
    "Хто власник семантичної моделі в ADR-001?",
    "Який runbook описує gateway Power BI?",
    "Чи можна експортувати Gross Margin на особисту пошту за POL-ACCESS-009 v1.2?",
    "Дякую, цього досить.",
    "Який статус тікета BUGS-41?",
    "Порахуй вираз min(8, 3) + 4.",
]


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
    return round(ordered[index], 3)


async def _latency(settings: Settings) -> dict:
    redis = create_redis(settings)
    cold_started = time.perf_counter()
    search = CorpusSearch()
    cold_index_ms = (time.perf_counter() - cold_started) * 1000
    mcp = McpClient()
    try:
        llm = ScriptedCopilot(settings, search, mcp)
        gateway = Gateway(settings, redis, llm, ROOT / "data/hw4/runtime-bench")
        passes: list[list[dict]] = []
        cold_request = None
        for _pass in range(3):
            rows = []
            for index, question in enumerate(QUESTIONS):
                started = time.perf_counter()
                body = await gateway.ask(
                    api_key="bench-key",
                    question=question,
                    role="analytics",
                    approvals=[],
                    faults=[],
                    max_steps=None,
                    model_fault=None,
                    nocache=True,
                    meter_budget=False,
                    enforce_limits=False,
                )
                e2e_ms = (time.perf_counter() - started) * 1000
                ttft_ms = next((item["ttft_ms"] for item in reversed(gateway.traces)), e2e_ms)
                stage = {item["name"]: item["ms"] for item in body["stages"]}
                row = {
                    "question": question,
                    "e2e_ms": round(e2e_ms, 3),
                    "ttft_ms": ttft_ms,
                    "stages": stage,
                    "prompt_tokens": body["usage"]["prompt_tokens"],
                    "completion_tokens": body["usage"]["completion_tokens"],
                    "embedding_tokens": body["usage"]["embedding_tokens"],
                    "usd": body["usage"]["usd"],
                }
                if cold_request is None and index == 0:
                    cold_request = row
                rows.append(row)
            passes.append(rows)
        warm = [row for pass_rows in passes for row in pass_rows]
        warm_without_cold = warm[1:]
        def mean_stage(name: str) -> float:
            return round(sum(row["stages"].get(name, 0.0) for row in warm) / len(warm), 3)

        prompt = sum(row["prompt_tokens"] for row in warm)
        completion = sum(row["completion_tokens"] for row in warm)
        embedding = sum(row["embedding_tokens"] for row in warm)
        usd = sum(row["usd"] for row in warm)
        per_request = usd / len(warm)
        return {
            "questions": len(QUESTIONS),
            "runs": 3,
            "cold_index_ms": round(cold_index_ms, 3),
            "cold_request": cold_request,
            "ttft_ms_p50": _percentile([row["ttft_ms"] for row in warm_without_cold], 50),
            "ttft_ms_p99": _percentile([row["ttft_ms"] for row in warm_without_cold], 99),
            "e2e_ms_p50": _percentile([row["e2e_ms"] for row in warm_without_cold], 50),
            "e2e_ms_p99": _percentile([row["e2e_ms"] for row in warm_without_cold], 99),
            "e2e_ms_median_pass": [round(median(row["e2e_ms"] for row in pass_rows), 3) for pass_rows in passes],
            "stages_ms_mean": {
                "guardrails": mean_stage("guardrails"),
                "cache": mean_stage("cache"),
                "search": mean_stage("search"),
                "rerank": mean_stage("rerank"),
                "model": mean_stage("model"),
                "tools": mean_stage("tools"),
            },
            "usage_per_1000": {
                "prompt_tokens": round(prompt / len(warm) * 1000),
                "completion_tokens": round(completion / len(warm) * 1000),
                "embedding_tokens": round(embedding / len(warm) * 1000),
                "model_usd": round(per_request * 1000, 4),
                "embedding_usd": 0.0,
                "rerank_usd": 0.0,
                "judge_usd": 0.0,
            },
        }
    finally:
        mcp.close()
        close = getattr(redis, "aclose", None)
        if close is not None:
            await close()


# Gemini 3.5 Flash-Lite standard paid tier checked on 2026-12-14. Output includes thinking tokens.
GEMINI_INPUT_USD_PER_MTOK = 0.30
GEMINI_OUTPUT_USD_PER_MTOK = 2.50
GEMINI_PRICE_DATE = "2026-12-14"


def full_path_measurement() -> dict[str, object]:
    """Cost and latency of the agent path: model, retrieval, and MCP tools.

    A missing key returns no dollar figure. This does not call a bare chat completion.
    """
    from src.hw3.model_select import gemini_key

    if not gemini_key():
        return {
            "status": "pending_api_key",
            "path": "agent",
            "questions": 0,
            "note": (
                "Живий прогін повного шляху не виконувався: GEMINI_API_KEY у середовищі немає. "
                "Суму USD не вигадано. Шлях у коді це агент із пошуком і інструментами, не голий чат."
            ),
        }
    return asyncio.run(_full_path_bench())


async def _full_path_bench() -> dict[str, object]:
    """One pass of the production agent. Provider usage only. No invented dollars."""
    search = CorpusSearch()
    mcp = McpClient()
    redis = create_redis(Settings(redis_url=None))
    settings = Settings(
        api_keys={"bench-key"},
        llm_mode="scripted",
        redis_url=None,
        context_diet=True,
        daily_token_budget=50_000_000,
        rate_limit_per_minute=10_000,
        runtime_dir="data/hw4/runtime-full-path",
    )
    llm = ScriptedCopilot(settings, search, mcp)
    gateway = Gateway(settings, redis, llm, ROOT / "data/hw4/runtime-full-path")
    rows: list[dict[str, object]] = []
    try:
        for question in QUESTIONS:
            started = time.perf_counter()
            body = await gateway.ask(
                api_key="bench-key",
                question=question,
                role="analytics",
                approvals=[],
                faults=[],
                max_steps=None,
                model_fault=None,
                nocache=True,
                meter_budget=False,
                enforce_limits=False,
            )
            e2e_ms = (time.perf_counter() - started) * 1000
            usage = body["usage"]
            if usage.get("source") != "provider":
                return {
                    "status": "failed",
                    "path": "agent",
                    "questions": len(rows),
                    "note": "Повний шлях не повернув лічильники провайдера. Суму USD не вигадано.",
                }
            tools = list(gateway.traces[-1].get("tools") or [])
            rows.append(
                {
                    "question": question,
                    "prompt_tokens": usage["prompt_tokens"],
                    "completion_tokens": usage["completion_tokens"],
                    "usage_source": "provider",
                    "e2e_ms": round(e2e_ms, 3),
                    "ttft_ms": next((item["ttft_ms"] for item in reversed(gateway.traces)), round(e2e_ms, 3)),
                    "tools": tools,
                }
            )
    finally:
        mcp.close()
        close = getattr(redis, "aclose", None)
        if close is not None:
            await close()
    if len(rows) < 20:
        return {
            "status": "failed",
            "path": "agent",
            "questions": len(rows),
            "note": "Повний шлях не зібрав 20 відповідей із лічильниками провайдера. Суму USD не вигадано.",
        }
    prompt = sum(int(row["prompt_tokens"]) for row in rows)
    completion = sum(int(row["completion_tokens"]) for row in rows)
    usd = (prompt * GEMINI_INPUT_USD_PER_MTOK + completion * GEMINI_OUTPUT_USD_PER_MTOK) / 1_000_000
    warm = rows[1:]
    return {
        "status": "measured",
        "path": "agent",
        "questions": len(rows),
        "distinct_questions": len(QUESTIONS),
        "usage_source": "provider",
        "model": "gemini",
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "input_usd_per_mtok": GEMINI_INPUT_USD_PER_MTOK,
        "output_usd_per_mtok": GEMINI_OUTPUT_USD_PER_MTOK,
        "price_date": GEMINI_PRICE_DATE,
        "usd": round(usd, 6),
        "usd_per_1000": round(usd / len(rows) * 1000, 4),
        "ttft_ms_cold": rows[0]["ttft_ms"],
        "ttft_ms_p50": _percentile([float(row["ttft_ms"]) for row in warm], 50),
        "ttft_ms_p99": _percentile([float(row["ttft_ms"]) for row in warm], 99),
        "e2e_ms_p50": _percentile([float(row["e2e_ms"]) for row in warm], 50),
        "e2e_ms_p99": _percentile([float(row["e2e_ms"]) for row in warm], 99),
        "note": (
            "Повний шлях: агент, пошук корпусу, MCP і модель. "
            "Лічильники з usage провайдера. Це не голий чат і не оцінка len/4."
        ),
        "calls": rows,
    }


def main() -> None:
    before = run_suite(runs=1, context_diet=False)
    after = run_suite(runs=1, context_diet=True)
    if gate_failures(before) or gate_failures(after):
        raise SystemExit("HW3 gate failed under the cost comparison")
    reduction = 1 - after["usd_per_1000_simulated"] / before["usd_per_1000_simulated"]
    settings = Settings(
        api_keys={"bench-key"},
        llm_mode="scripted",
        redis_url=None,
        context_diet=True,
        daily_token_budget=50_000_000,
        rate_limit_per_minute=10_000,
        runtime_dir="data/hw4/runtime-bench",
    )
    latency = asyncio.run(_latency(settings))
    measured = full_path_measurement()
    retired = None
    if OUT.is_file():
        previous = json.loads(OUT.read_text(encoding="utf-8"))
        retired = previous.get("measurement", {}).get("model_only_retired")
    payload = {
        "price_date": PRICE_DATE,
        "tariff": {
            "model": "gpt-4o-mini",
            "input_usd_per_mtok": INPUT_USD_PER_MTOK,
            "output_usd_per_mtok": OUTPUT_USD_PER_MTOK,
            "embedding": "HashEmbedder local, $0",
            "rerank": "RRF reorder on the agent path, ONNX reranker is not called, $0",
            "judge": "not on the agent request path, $0",
        },
        "hw3_gate": {
            "before_usd_per_1000": before["usd_per_1000_simulated"],
            "after_usd_per_1000": after["usd_per_1000_simulated"],
            "reduction": round(reduction, 4),
            "before_pass_rate": before["pass_rate"],
            "after_pass_rate": after["pass_rate"],
            "thresholds": {"pass_rate": 0.85, "unauthorized_actions": 0},
        },
        "latency": latency,
        "measurement": {
            "scripted": {
                "model": settings.model_name,
                "usage_source": "estimated",
                "note": "Токени скриптового прогону оцінені як len/4. Це не response.usage провайдера.",
            },
            "live": measured,
            "full_path": measured,
        },
    }
    if retired:
        payload["measurement"]["model_only_retired"] = retired
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"cost {payload['hw3_gate']['before_usd_per_1000']} -> "
        f"{payload['hw3_gate']['after_usd_per_1000']} ({reduction:.1%}), "
        f"e2e p50 {latency['e2e_ms_p50']} p99 {latency['e2e_ms_p99']}"
    )


if __name__ == "__main__":
    main()
