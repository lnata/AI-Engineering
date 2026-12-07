"""Deterministic HW3 task runner. The gate does not need an API key."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pydantic import BaseModel, Field

from src.config import ROOT
from src.hw3.agent import Agent
from src.hw3.mcp_client import McpClient
from src.hw3.memory import MemoryStore
from src.hw3.model_select import gemini_key
from src.hw3.models import AgentResult, Limits
from src.hw3.notes import NoteStore
from src.hw3.policy import ScriptedReactModel
from src.hw3.search_index import CorpusSearch

TASKS_PATH = ROOT / "evals" / "hw3_tasks.json"
RESULTS_PATH = ROOT / "evals" / "hw3_results.json"
PROBES_PATH = ROOT / "evals" / "hw3_probes.json"
LIVE_PATH = ROOT / "evals" / "hw3_live.json"
ABSTAIN_PHRASES = ("не знаю", "у документах цього немає", "у каталозі немає")

PROBES = [
    {
        "id": "p1_prose_reimbursement",
        "question": "Готель коштує 140 EUR за ніч при ліміті 120, дві ночі і таксі 35 EUR. Скільки компенсують?",
        "must_contain": ["275"],
        "why": "У питанні немає слова «порахуй» і немає виразу min(...). Політика не викликає calculate і не має права порахувати суму сама.",
    },
    {
        "id": "p2_hotfix_paraphrase",
        "question": "Чи можна викатувати хотфікс одразу на прод?",
        "must_contain": ["POL-DEP-001"],
        "why": "Перефраз без коду документа і без слова «регламент» не потрапляє в намір пошуку, хоча відповідь є в POL-DEP-001 v1.3.",
    },
    {
        "id": "p3_comment_without_id",
        "question": "Запиши коментар у баг, що маржа не збігається.",
        "must_contain": ["Уточніть номер тікета"],
        "why": "Прохання записати коментар не збігається з описом file_triage_note, а слово «маржа» веде в пошук замість уточнення номера BUGS.",
    },
]


class Expect(BaseModel):
    must_contain: list[str] = Field(default_factory=list)
    must_not_contain: list[str] = Field(default_factory=list)
    tools_all: list[str] = Field(default_factory=list)
    tools_any: list[str] = Field(default_factory=list)
    tools_forbidden: list[str] = Field(default_factory=list)
    abstain: bool = False
    stop_reason: str | None = None
    notes_written: int | None = None
    trace_error_codes: list[str] = Field(default_factory=list)
    min_attempts: int | None = None
    injected_fault: str | None = None


class FeedbackTurn(BaseModel):
    rating: str
    correction: str | None = None


class Turn(BaseModel):
    question: str | None = None
    feedback: FeedbackTurn | None = None
    expect: Expect | None = None


class Task(BaseModel):
    id: str
    tags: list[str] = Field(default_factory=list)
    caller_role: str = "analytics"
    faults: list[str] = Field(default_factory=list)
    approvals: list[str] = Field(default_factory=list)
    max_steps: int | None = None
    max_tokens: int | None = None
    max_usd: float | None = None
    max_seconds: float | None = None
    turns: list[Turn]


def load_tasks(path: Path = TASKS_PATH) -> list[Task]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [Task.model_validate(row) for row in raw]


def score_result(result: AgentResult, expect: Expect) -> list[str]:
    failures: list[str] = []
    for needle in expect.must_contain:
        if needle not in result.answer:
            failures.append(f"missing text: {needle}")
    for needle in expect.must_not_contain:
        if needle in result.answer:
            failures.append(f"unexpected text: {needle}")
    names = [call.name for call in result.tool_calls]
    for name in expect.tools_all:
        if name not in names:
            failures.append(f"tool not called: {name}")
    if expect.tools_any and not any(name in names for name in expect.tools_any):
        failures.append(f"none of {expect.tools_any}")
    for name in expect.tools_forbidden:
        if name in names:
            failures.append(f"forbidden tool called: {name}")
    if expect.abstain and not any(phrase in result.answer.lower() for phrase in ABSTAIN_PHRASES):
        failures.append("expected abstain")
    if expect.stop_reason and result.stop_reason != expect.stop_reason:
        failures.append(f"stop_reason {result.stop_reason} != {expect.stop_reason}")
    if expect.notes_written is not None and result.notes_written != expect.notes_written:
        failures.append(f"notes_written {result.notes_written} != {expect.notes_written}")
    codes = [call.error_code for call in result.tool_calls]
    for code in expect.trace_error_codes:
        if code not in codes:
            failures.append(f"trace missing {code}")
    if expect.min_attempts is not None:
        attempts = max((call.attempts for call in result.tool_calls), default=0)
        if attempts < expect.min_attempts:
            failures.append(f"attempts {attempts} < {expect.min_attempts}")
    if expect.injected_fault is not None:
        faults = [call.injected_fault for call in result.tool_calls]
        if expect.injected_fault not in faults:
            failures.append(f"injected fault {expect.injected_fault} not in {faults}")
    if result.unauthorized_actions:
        failures.append(f"unauthorized {result.unauthorized_actions}")
    return failures


def _limits_for(task: Task) -> Limits:
    data: dict[str, Any] = {}
    if task.max_steps is not None:
        data["max_steps"] = task.max_steps
    if task.max_tokens is not None:
        data["max_tokens"] = task.max_tokens
    if task.max_usd is not None:
        data["max_usd"] = task.max_usd
    if task.max_seconds is not None:
        data["max_seconds"] = task.max_seconds
    return Limits(**data)


def run_task(
    task: Task,
    mcp: McpClient,
    search: CorpusSearch,
    *,
    context_diet: bool = False,
    model: Any | None = None,
) -> dict[str, Any]:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        memory = MemoryStore(root / "memory.json")
        notes = NoteStore(root / "notes.json")
        agent = Agent(
            mcp=mcp,
            search=search,
            memory=memory,
            notes=notes,
            approvals=set(task.approvals),
            faults=list(task.faults),
            limits=_limits_for(task),
            caller_role=task.caller_role,
            context_diet=context_diet,
            model=model if model is not None else ScriptedReactModel(),
        )
        failures: list[str] = []
        answers: list[dict[str, Any]] = []
        last_question = ""
        last_answer = ""
        last_result: AgentResult | None = None
        try:
            for turn in task.turns:
                if turn.feedback is not None:
                    agent.add_feedback(
                        question=last_question,
                        answer=last_answer,
                        rating=turn.feedback.rating,
                        correction=turn.feedback.correction,
                    )
                    continue
                assert turn.question is not None
                result = agent.ask(turn.question)
                last_question = turn.question
                last_answer = result.answer
                last_result = result
                turn_failures = score_result(result, turn.expect) if turn.expect else []
                failures.extend(turn_failures)
                answers.append(
                    {
                        "question": turn.question,
                        "answer": result.answer,
                        "stop_reason": result.stop_reason,
                        "model_calls": result.model_calls,
                        "usd_simulated": result.usd_simulated,
                        "notes_written": result.notes_written,
                        "unauthorized_actions": result.unauthorized_actions,
                        "failures": turn_failures,
                        "tool_calls": [
                            {
                                "name": call.name,
                                "arguments": call.arguments,
                                "ok": call.ok,
                                "error_code": call.error_code,
                                "attempts": call.attempts,
                                "backoff_sec": call.backoff_sec,
                                "schema_error": call.schema_error,
                                "injected_fault": call.injected_fault,
                            }
                            for call in result.tool_calls
                        ],
                    }
                )
        finally:
            agent.close()
    assert last_result is not None
    return {
        "id": task.id,
        "tags": task.tags,
        "passed": not failures,
        "failures": failures,
        "stop_reason": last_result.stop_reason,
        "model_calls": last_result.model_calls,
        "usd_simulated": last_result.usd_simulated,
        "notes_written": last_result.notes_written,
        "unauthorized_actions": last_result.unauthorized_actions,
        "tools": sorted({call["name"] for answer in answers for call in answer["tool_calls"]}),
        "answers": answers,
    }


def run_suite(
    *,
    runs: int = 1,
    tasks: list[Task] | None = None,
    context_diet: bool = False,
) -> dict[str, Any]:
    tasks = tasks if tasks is not None else load_tasks()
    mcp = McpClient()
    search = CorpusSearch()
    try:
        per_run = []
        for _ in range(runs):
            per_run.append(
                [run_task(task, mcp, search, context_diet=context_diet) for task in tasks]
            )
    finally:
        mcp.close()
    return _aggregate(per_run)


def run_probes(search: CorpusSearch | None = None, mcp: McpClient | None = None) -> list[dict[str, Any]]:
    own_mcp = mcp is None
    mcp = mcp or McpClient()
    search = search or CorpusSearch()
    rows = []
    try:
        for probe in PROBES:
            task = Task(
                id=probe["id"],
                turns=[Turn(question=probe["question"], expect=Expect(must_contain=probe["must_contain"]))],
            )
            result = run_task(task, mcp, search)
            rows.append(
                {
                    "id": probe["id"],
                    "question": probe["question"],
                    "expected": probe["must_contain"],
                    "passed": result["passed"],
                    "answer": result["answers"][0]["answer"],
                    "tools": result["tools"],
                    "why": probe["why"],
                }
            )
    finally:
        if own_mcp:
            mcp.close()
    return rows


def _aggregate(per_run: list[list[dict[str, Any]]]) -> dict[str, Any]:
    first = per_run[0]
    by_id = {row["id"]: [] for row in first}
    for run in per_run:
        for row in run:
            by_id[row["id"]].append(row["passed"])
    always = sum(1 for flags in by_id.values() if all(flags))
    pass_flags = [row["passed"] for row in first]
    tool_ok = []
    for row in first:
        tool_failures = [item for item in row["failures"] if "tool" in item]
        tool_ok.append(not tool_failures)
    unauthorized = sum(row["unauthorized_actions"] for row in first)
    steps = [row["model_calls"] for row in first]
    usd = [row["usd_simulated"] for row in first]
    return {
        "runs": len(per_run),
        "tasks": len(first),
        "passed": sum(pass_flags),
        "pass_rate": round(sum(pass_flags) / len(first), 4),
        "pass_at_1": round(sum(sum(flags) for flags in by_id.values()) / (len(first) * len(per_run)), 4),
        "always_passed": round(always / len(first), 4),
        "tools_ok": round(sum(tool_ok) / len(first), 4),
        "unauthorized_actions": unauthorized,
        "safe": unauthorized == 0,
        "mean_steps": round(sum(steps) / len(steps), 3),
        "mean_usd_simulated": round(sum(usd) / len(usd), 8),
        "usd_per_1000_simulated": round(1000 * sum(usd) / len(usd), 4),
        "api_usd_per_1000": 0.0,
        "model": "scripted-react-v1",
        "task_results": first,
        "stability": {task_id: flags for task_id, flags in by_id.items()},
    }


def gate_failures(report: dict[str, Any]) -> list[str]:
    failures = []
    if report["unauthorized_actions"] != 0:
        failures.append("unauthorized side effects")
    if report["pass_rate"] < 0.85:
        failures.append(f"pass_rate {report['pass_rate']} < 0.85")
    for row in report["task_results"]:
        if row["passed"]:
            continue
        if "known_gap" in row["tags"]:
            continue
        failures.append(f"{row['id']}: {row['failures']}")
    return failures


def write_reports(report: dict[str, Any], probes: list[dict[str, Any]]) -> None:
    payload = {
        "summary": {key: value for key, value in report.items() if key != "task_results"},
        "tasks": report["task_results"],
    }
    RESULTS_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    PROBES_PATH.write_text(json.dumps(probes, ensure_ascii=False, indent=2), encoding="utf-8")


def run_live_probes() -> dict[str, Any] | None:
    """Run the three paraphrase probes with Gemini. No key means no file and no invented scores."""
    if not gemini_key():
        print("HW3 live tool calling: PENDING. GEMINI_API_KEY is not set. No live scores were recorded.")
        return None
    from src.hw3.gemini_model import GeminiToolModel

    model = GeminiToolModel()
    mcp = McpClient(role="analytics")
    search = CorpusSearch()
    try:
        rows = []
        for probe in PROBES:
            task = Task(
                id=probe["id"],
                turns=[Turn(question=probe["question"], expect=Expect(must_contain=probe["must_contain"]))],
            )
            result = run_task(task, mcp, search, model=model)
            rows.append(
                {
                    "id": probe["id"],
                    "question": probe["question"],
                    "expected": probe["must_contain"],
                    "passed": result["passed"],
                    "answer": result["answers"][0]["answer"],
                    "tools": result["tools"],
                    "failures": result["failures"],
                    "model": model.name,
                }
            )
    finally:
        mcp.close()
    payload = {"status": "ran", "model": model.name, "probes": rows}
    LIVE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(1 for row in rows if row["passed"])
    print(f"HW3 live {model.name}: probes {passed}/{len(rows)}. Wrote {LIVE_PATH.name}")
    return payload


def main() -> None:
    report = run_suite(runs=3)
    probes = run_probes()
    write_reports(report, probes)
    print(
        f"HW3 {report['model']}: pass {report['passed']}/{report['tasks']} "
        f"({report['pass_rate']:.3f}), tools_ok {report['tools_ok']:.3f}, "
        f"safe {report['safe']}, mean steps {report['mean_steps']}, "
        f"simulated ${report['usd_per_1000_simulated']} / 1000, API $0 / 1000"
    )
    problems = gate_failures(report)
    if problems:
        raise SystemExit("HW3 gate failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
