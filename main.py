#!/usr/bin/env python3
"""Unified CLI entrypoint for Analytics Ticket Copilot (branch `hw3`: defaults to the HW3 agent)."""

from __future__ import annotations

import argparse
import sys

from dotenv import load_dotenv

from src.config import ROOT, load_config
from src.extract import run_extraction


def _run_hw2_pipeline(*, require_cloud: bool, prompt_version: str) -> None:
    from src.hw2.eval_rag import check_ci_thresholds, run_end_to_end_rag_eval
    from src.hw2.index import DEFAULT_QDRANT_PATH, build_persistent_index
    from src.hw2.llm_runtime import resolve_cloud_provider
    from src.hw2.rag import run_demo_suite

    mode_prov = "cloud" if require_cloud else "auto"
    resolved = resolve_cloud_provider(mode_prov, require_cloud=require_cloud)
    label = resolved if resolved != "auto" else "local ONNX + extractive/rubric ($0)"
    print(f"=== Running HW2 Pipeline (provider={label}, prompt={prompt_version}) ===", flush=True)

    if not DEFAULT_QDRANT_PATH.exists() or not any(DEFAULT_QDRANT_PATH.iterdir()):
        meta = build_persistent_index()
        print(f"Built Qdrant index ({meta.chunks_count} chunks, dim={meta.embedding_dim}).", flush=True)

    demo = run_demo_suite(provider=mode_prov, prompt_version=prompt_version)  # type: ignore[arg-type]
    print(f"Generated {demo['total_questions']} cited RAG demo answers -> data/hw2_rag/sample_answers.json", flush=True)

    report, calib = run_end_to_end_rag_eval(
        provider=mode_prov,  # type: ignore[arg-type]
        judge_provider=mode_prov,  # type: ignore[arg-type]
    )
    prod = report.configurations[-1]
    print(
        f"HW2 Eval Complete ({report.rag_provider} | judge={report.judge_name}):\n"
        f"  overall={prod.overall_composite_score:.3f} | abstention={prod.abstention_accuracy:.3f} | "
        f"cite_source={prod.citation_source_hit_rate:.3f} | fact_cov={prod.fact_coverage_mean:.3f} | "
        f"faithfulness={prod.faithfulness_mean:.3f} | judge_score={prod.judge_correctness_mean:.3f}\n"
        f"  judge_calibration: {calib.exact_matches}/{calib.total_cases} ({calib.agreement_rate:.1%}, kappa={calib.cohens_kappa:.3f})"
    )
    failures = check_ci_thresholds(prod, calib)
    if failures:
        print("CI QUALITY GATE FAILED: " + "; ".join(failures), file=sys.stderr)
        raise SystemExit(1)


def _run_hw3_pipeline() -> None:
    from src.hw3.eval_runner import main as run_hw3

    run_hw3()


def answer_hw3(question: str, *, role: str, approvals: list[str], faults: str) -> None:
    from src.hw3.agent import Agent
    from src.hw3.jira_publish import open_note_store
    from src.hw3.memory import MemoryStore

    runtime = ROOT / "data" / "hw3" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    agent = Agent(
        memory=MemoryStore(runtime / "memory.json"),
        notes=open_note_store(runtime / "notes.json"),
        approvals=set(approvals),
        faults=[item.strip() for item in faults.split(",") if item.strip()],
        caller_role=role,
    )
    try:
        result = agent.ask(question)
    finally:
        agent.close()
    print(result.answer)
    print(
        f"\n[model={agent.model.name} stop={result.stop_reason} steps={result.model_calls} "
        f"tools={','.join(call.name for call in result.tool_calls) or '-'} "
        f"notes={result.notes_written} simulated_usd={result.usd_simulated}]"
    )


def main() -> None:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Analytics Ticket Copilot CLI (HW3 agent by default)")
    parser.add_argument("--serve", action="store_true", help="Start the HW4 API on port 8000")
    parser.add_argument("--hw1", action="store_true", help="Run HW1 structured Jira ticket extraction")
    parser.add_argument("--hw3-ask", default=None, help="Ask the HW3 agent one question")
    parser.add_argument(
        "--hw3-live",
        action="store_true",
        help="Run the three paraphrase probes with Gemini tool calling. Pending when no key is set.",
    )
    parser.add_argument("--role", default="analytics", help="Caller role for the MCP ticket catalog")
    parser.add_argument("--approve", action="append", default=[], help="Idempotency key approved in code")
    parser.add_argument("--faults", default="", help="Injected tool faults, for example timeout or schema")
    parser.add_argument("--hw2-rag", action="store_true", help="Run HW2 cited RAG demo or single --question")
    parser.add_argument("--hw2-eval", action="store_true", help="Run HW2 judge calibration + 28-question RAG eval")
    parser.add_argument(
        "--hw2-llm",
        action="store_true",
        help="Require GEMINI_API_KEY/OPENAI_API_KEY in .env and refresh all HW2 RAG & Judge artifacts with live LLM",
    )
    parser.add_argument("--question", default=None, help="Single question for --hw2-rag mode")
    parser.add_argument("--config", default=None, help="HW1 config: config.yaml | config.ollama.yaml | config.lmstudio.yaml")
    parser.add_argument("--limit", type=int, default=None, help="HW1: process only first N tickets")
    parser.add_argument("--ids", nargs="*", default=None, help="HW1: process only these ticket ids")
    parser.add_argument("--sampling", default=None, help="HW1: override sampling profile (default|creative)")
    parser.add_argument("--prompt-version", default=None, help="Override prompt version (e.g. v1, v2)")
    args = parser.parse_args()

    if args.serve:
        import uvicorn

        uvicorn.run("src.hw4.api:app", host="0.0.0.0", port=8000)
        return

    hw2_requested = args.hw2_rag or args.hw2_eval or args.hw2_llm or args.question
    if args.hw3_live and not hw2_requested:
        from src.hw3.eval_runner import run_live_probes

        run_live_probes()
        return
    if args.hw3_ask and not hw2_requested:
        answer_hw3(args.hw3_ask, role=args.role, approvals=args.approve, faults=args.faults)
        return

    # Route explicit --hw1 or HW1-specific flags to HW1 extraction
    wants_hw1 = args.hw1 or args.ids is not None or args.limit is not None or args.sampling is not None or args.config is not None
    if wants_hw1 and not hw2_requested:
        cfg = load_config(args.config or "config.yaml")
        if args.sampling:
            cfg.run.sampling_profile = args.sampling
        if args.prompt_version:
            cfg.run.prompt_version = args.prompt_version
        run_extraction(cfg=cfg, limit=args.limit, ticket_ids=args.ids)
        return

    if args.hw2_llm:
        _run_hw2_pipeline(require_cloud=True, prompt_version=args.prompt_version or "v2")
        return

    if args.hw2_eval:
        from src.hw2.eval_rag import check_ci_thresholds, run_end_to_end_rag_eval

        report, calib = run_end_to_end_rag_eval()
        prod = report.configurations[-1]
        print(
            f"HW2 RAG Eval ({report.rag_provider} | {report.judge_name}): overall={prod.overall_composite_score:.3f}, "
            f"faithfulness={prod.faithfulness_mean:.3f}, abstention={prod.abstention_accuracy:.3f}, "
            f"judge_agreement={calib.agreement_rate:.1%}"
        )
        if check_ci_thresholds(prod, calib):
            raise SystemExit(1)
        return

    if args.hw2_rag or args.question:
        from src.hw2.models import SearchFilters
        from src.hw2.rag import RAGPipeline, run_demo_suite

        pv = args.prompt_version or "v2"
        if not args.question:
            report = run_demo_suite(prompt_version=pv)
            print(f"Completed HW2 RAG demo suite ({report['total_questions']} questions).")
            return
        pipe = RAGPipeline()
        try:
            res = pipe.answer(args.question, prompt_version=pv, filters=SearchFilters(is_latest=True))
            print(res.rag_answer.answer if res.rag_answer else f"ERROR: {res.error}")
        finally:
            pipe.close()
        return

    # Default zero-flag invocation (`python main.py` / `make run`) executes the HW3 agent gate.
    _run_hw3_pipeline()


if __name__ == "__main__":
    main()
