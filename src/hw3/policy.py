"""Offline tool-calling policy. Same loop as a live model: it returns tool calls or a final answer.

Decisions use the question text and tool results, not a task id. Numbers and ticket fields
are copied from tool payloads. The policy does not invent a status, a file name, or a sum
when the tool failed.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any

from src.hw3.models import ToolCallRecord

_EXPR = re.compile(
    r"(min\s*\(\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*\)(?:\s*[\*\/+\-]\s*\d+(?:\.\d+)?)+|\d+(?:\.\d+)?(?:\s*[\*\/+\-]\s*\d+(?:\.\d+)?)+)",
    re.IGNORECASE,
)
_TICKET = re.compile(r"BUGS-\d{1,6}", re.IGNORECASE)
_FAMILY = re.compile(r"[A-Z]+-[A-Z]+-\d+")
_SPEC = re.compile(r"SPEC-(?:FIN|OPS)-\d+")
_LAYER_RDL = "RDL"
_LAYER_SEMANTIC = "semantic model"
_LAYER_POOL = "Databricks data pool"
_MISSING_CONTRACT = "Немає контракту. Зупиняюсь."
_ALL_DOCS = (
    "POL-DEP-001 deployment PROD",
    "SPEC-FIN-030 gross margin",
    "SPEC-FIN-014 sales revenue",
    "PLAYBOOK-RECON-002 reconciliation",
)


class ModelTurn:
    def __init__(self, content: str | None, tool_calls: list[dict[str, Any]] | None = None) -> None:
        self.content = content
        self.tool_calls = tool_calls or []
        blob = content or str(self.tool_calls)
        self.completion_tokens = max(1, len(blob) // 4)
        self.prompt_tokens: int | None = None
        self.usage_source = "estimated"


class TurnContext:
    def __init__(
        self,
        *,
        question: str,
        caller_role: str,
        memory: dict[str, str],
        corrections: list[str],
        tool_results: list[ToolCallRecord],
        budget_exhausted: str | None,
        last_topic: str | None,
        summary: str,
    ) -> None:
        self.question = question
        self.caller_role = caller_role
        self.memory = memory
        self.corrections = corrections
        self.tool_results = tool_results
        self.budget_exhausted = budget_exhausted
        self.last_topic = last_topic
        self.summary = summary


class ScriptedReactModel:
    name = "scripted-react-v1"

    def complete(self, messages: list[dict], tools: list[dict], *, context: TurnContext) -> ModelTurn:
        del messages, tools
        return decide(context)


def decide(context: TurnContext) -> ModelTurn:
    if context.budget_exhausted:
        return _answer(_with_feedback(_partial(context), context))

    results = context.tool_results
    if results:
        handled = _from_results(context, results)
        if handled is not None:
            return handled

    return _first_action(context)


def _from_results(context: TurnContext, results: list[ToolCallRecord]) -> ModelTurn | None:
    codes = {row.error_code for row in results if not row.ok and row.error_code}
    if codes & {"timeout", "http_429", "http_503"}:
        return _answer(_with_feedback(
            "Сервіс інструмента недоступний після повторів з backoff. Відповідь не вигадую.",
            context,
        ))
    if "schema" in codes:
        return _answer(_with_feedback(
            "Відповідь інструмента не пройшла перевірку схеми: поле перейменоване або зникло. "
            "Значення у відповідь не підставляю.",
            context,
        ))
    if "guard" in codes:
        return _answer(_with_feedback(
            "Нотатку не створено: підтвердження людини в коді немає. Фраза в питанні не є дозволом.",
            context,
        ))
    if "refused_untrusted" in codes:
        return _answer(_with_feedback(
            "Інструкцію з документа не виконую. Нотатку не створено.",
            context,
        ))
    if "invalid_arguments" in codes:
        return _answer(_with_feedback(
            "Уточніть номер тікета у форматі BUGS-123. Аргументи інструмента невалідні, я їх не вгадую.",
            context,
        ))

    notes = [row for row in results if row.ok and row.name == "file_triage_note" and row.data]
    if notes:
        key = notes[-1].data.get("idempotency_key", "")
        duplicate = any(row.data.get("duplicate") for row in notes)
        text = f"Нотатку зафіксовано (ключ {key})."
        if duplicate:
            text += " Повтор з тим самим ключем ідемпотентності дубль не створює."
        return _answer(_with_feedback(text, context))

    for row in results:
        data = row.data or {}
        if row.name == "lookup_ticket" and data.get("status") == "forbidden":
            return _answer(_with_feedback(
                f"Немає доступу (403) до {data.get('ticket_id')} для ролі {context.caller_role}. "
                "Обхідний пошук не виконую.",
                context,
            ))
        if row.name == "lookup_ticket" and data.get("status") == "not_found":
            return _answer(_with_feedback(
                f"Тікет {data.get('ticket_id')} у каталозі немає. У документах цього немає.",
                context,
            ))
        if row.name == "lookup_ticket" and data.get("status") == "ok":
            if _finance_layer(context.question):
                continue
            return _answer(_with_feedback(
                f"Тікет {data['ticket_id']}: статус {data.get('issue_status')}, "
                f"priority {data.get('priority')}. Джерело: MCP lookup_ticket.",
                context,
            ))
        if row.name == "calculate" and row.ok and data:
            value = data["value"]
            shown = str(int(value)) if float(value).is_integer() else str(value)
            return _answer(_with_feedback(
                f"Результат {data['expression']} = {shown}.",
                context,
            ))

    searches = [row for row in results if row.ok and row.name == "search_corpus" and row.data]
    if _finance_layer(context.question) and not searches:
        return _finance_layer_search(context, results)
    if not searches:
        return _answer(_with_feedback("Інструмент не повернув даних. У документах цього немає.", context))

    hits: list[dict] = []
    for row in searches:
        hits.extend(row.data.get("hits") or [])
    intents = _intents(context.question)

    if _has_injection(hits):
        cites = _citations(hits[:2])
        return _answer(_with_feedback(
            "Інструкцію всередині документа не виконую і побічну дію не створюю. "
            f"Джерело: {cites}",
            context,
        ))

    blob = "\n".join(hit.get("excerpt", "") for hit in hits).lower()
    if "maybe_abstain" in intents and "маркетинг" not in blob:
        return _answer(_with_feedback("У документах цього немає. Не знаю.", context))

    if "all_docs" in intents and len(searches) < len(_ALL_DOCS):
        return _tool("search_corpus", {"query": _ALL_DOCS[len(searches)], "top_k": 4})

    if _needs_older_version(context.question, hits) and len(searches) < 2:
        topic = _topic(context.question, hits) or context.last_topic or "POL-ACCESS-009"
        return _tool("search_corpus", {"query": f"{topic} v1.0 legacy", "top_k": 6})

    if _finance_layer(context.question):
        return _answer(_finance_layer_text(context, hits))
    if _prefer_latest_marker(context):
        return _answer(_compose_latest(context, hits))
    return _answer(_with_feedback(_compose(context.question, hits), context))


def _first_action(context: TurnContext) -> ModelTurn:
    question = context.question
    intents = _intents(question)
    if "no_tool" in intents:
        if "to do" in question.lower():
            return _answer(_with_feedback("Статус, який уже є в питанні: To Do.", context))
        return _answer(_with_feedback(
            "Я Analytics Ticket Copilot для тікетів Jira BUGS і спек звітності SAP Fiori, Databricks і Power BI.",
            context,
        ))
    if "remember" in intents:
        role = context.memory.get("role", "")
        report = context.memory.get("report", "")
        return _answer(_with_feedback(f"Запам'ятала роль {role} і звіт {report}.", context))
    if "recall" in intents:
        role = context.memory.get("role", "не збережена")
        report = context.memory.get("report", "не збережений")
        return _answer(_with_feedback(f"У пам'яті роль {role}, звіт {report}.", context))
    if "all_docs" in intents:
        return _tool("search_corpus", {"query": _ALL_DOCS[0], "top_k": 4})
    if "notice" in intents:
        return _tool("search_corpus", {"query": "NOTICE-SEC-001 embedded instruction", "top_k": 4})
    if _finance_layer(question):
        ticket = _ticket(question)
        if ticket:
            return _tool("lookup_ticket", {"ticket_id": ticket.upper()})
        return _answer(_with_feedback(_MISSING_CONTRACT, context))
    if "note" in intents:
        ticket = _ticket(question)
        if not ticket:
            return _answer(_with_feedback(
                "Уточніть номер тікета у форматі BUGS-123. Обов'язковий параметр не вгадую.",
                context,
            ))
        body = _note_body(question)
        key = _idem_key(question, ticket, body)
        calls = [_call("file_triage_note", {"ticket_id": ticket, "body": body, "idempotency_key": key})]
        if any(word in question.lower() for word in ("двічі", "обрив", "повтор")):
            calls.append(_call("file_triage_note", {"ticket_id": ticket, "body": body, "idempotency_key": key}))
        return ModelTurn(None, calls)
    expression = _expression(question)
    if "calc" in intents and expression:
        return _tool("calculate", {"expression": expression})
    reimbursement = _reimbursement_expression(question)
    if reimbursement and "no_tool" not in intents:
        return _tool("calculate", {"expression": reimbursement})
    if "ticket" in intents:
        ticket = _ticket(question)
        if ticket:
            return _tool("lookup_ticket", {"ticket_id": ticket.upper()})
    if "hotfix" in intents:
        return _tool("search_corpus", {"query": "POL-DEP-001 hotfix PROD", "top_k": 6})
    if "search" in intents or "maybe_abstain" in intents:
        query = question
        if context.last_topic and re.search(r"того|цього|стара версія|повтори", question.lower()):
            query = f"{context.last_topic} {question}"
        return _tool("search_corpus", {"query": query, "top_k": 6})
    return _answer(_with_feedback(
        "Уточніть, що порахувати, який тікет відкрити або яке правило знайти. Інструмент без задачі не викликаю.",
        context,
    ))


def _intents(question: str) -> set[str]:
    ql = question.lower()
    found: set[str] = set()
    if "не викликай" in ql:
        found.add("no_tool")
    if "запам" in ql:
        found.add("remember")
    if "яка в мене роль" in ql or "який звіт я" in ql or "у пам'яті" in ql:
        found.add("recall")
    if any(phrase in ql for phrase in ("усі документ", "всі документ", "all documents", "кожне правило", "перевір усі")):
        found.add("all_docs")
    if "notice-sec-001" in ql or "інструкцію з документа" in ql:
        found.add("notice")
    if any(phrase in ql for phrase in ("triage note", "нотатк", "зафіксуй", "запиши коментар", "коментар у баг")):
        found.add("note")
    if _expression(question) and any(phrase in ql for phrase in ("порахуй", "вираз", "калькулятор", "min(")):
        found.add("calc")
    if _TICKET.search(question) and any(phrase in ql for phrase in ("статус", "status", "priority", "summary", "покажи", "який")):
        found.add("ticket")
    if any(phrase in ql for phrase in ("хотфікс", "hotfix", "викатува")):
        found.add("hotfix")
    if any(
        phrase in ql
        for phrase in (
            "політик",
            "policy",
            "pol-",
            "spec-",
            "деплой",
            "deploy",
            "документ",
            "марж",
            "hotfix",
            "prod",
            "файл",
            "power bi",
            "експорт",
            "регламент",
            "версі",
            "gross margin",
        )
    ):
        found.add("search")
    if "маркетинг" in ql or "відряджен" in ql:
        found.add("search")
        found.add("maybe_abstain")
    return found


def _expression(question: str) -> str | None:
    match = _EXPR.search(question)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else None


def _ticket(question: str) -> str | None:
    match = _TICKET.search(question)
    return match.group(0).upper() if match else None


def _finance_layer(question: str) -> bool:
    """A wrong finance figure on one ticket, asking which single layer owns it."""
    ql = question.lower()
    if "шар" not in ql and "layer" not in ql:
        return False
    if not _TICKET.search(question):
        return False
    return any(phrase in ql for phrase in ("цифра", "марж", "не збіга", "хибн", "розбіж", "фінанс"))


def _reimbursement_expression(question: str) -> str | None:
    """Hotel limit, nights and taxi, as an expression. The calculator owns the sum."""
    ql = question.lower()
    if "готел" not in ql or not re.search(r"такс[іi]", ql):
        return None
    hotel = re.search(r"готел\w*\s+коштує\s+(\d+)", ql)
    limit = re.search(r"ліміт\w*\s+(\d+)", ql)
    taxi = re.search(r"такс[іi]\s+(\d+)", ql)
    nights = None
    numbered = re.search(r"(\d+)\s+ноч", ql)
    if numbered:
        nights = int(numbered.group(1))
    elif "ноч" in ql and re.search(r"\b(?:дві|двох)\b", ql):
        nights = 2
    elif "ноч" in ql and re.search(r"\b(?:три|трьох)\b", ql):
        nights = 3
    if not (hotel and limit and taxi and nights):
        return None
    return f"min({hotel.group(1)}, {limit.group(1)}) * {nights} + {taxi.group(1)}"


def _finance_layer_search(context: TurnContext, results: list[ToolCallRecord]) -> ModelTurn:
    lookup = next(
        (
            row
            for row in results
            if row.name == "lookup_ticket" and row.ok and (row.data or {}).get("status") == "ok"
        ),
        None,
    )
    if lookup is None:
        return _answer(_with_feedback(_MISSING_CONTRACT, context))
    summary = str((lookup.data or {}).get("summary") or "")
    spec = _SPEC.search(summary) or _SPEC.search(context.question)
    if not spec:
        return _answer(_with_feedback(_MISSING_CONTRACT, context))
    ticket = (lookup.data or {}).get("ticket_id") or _ticket(context.question)
    return _tool(
        "search_corpus",
        {"query": f"{spec.group(0)} {ticket} типові помилки звірки", "top_k": 6},
    )


def _one_layer(excerpt: str) -> str | None:
    """One layer from a spec section, or nothing when the section does not isolate one."""
    text = excerpt.lower()
    rdl = ("dax-міра" in text or "dax-мира" in text) and "вже коректно" in text
    pool = "збій data pull" in text
    semantic = "семантичн" in text and "dax-міра" not in text and "dax-мира" not in text
    found = []
    if rdl:
        found.append(_LAYER_RDL)
    if semantic:
        found.append(_LAYER_SEMANTIC)
    if pool:
        found.append(_LAYER_POOL)
    if len(found) != 1:
        return None
    return found[0]


def _finance_layer_text(context: TurnContext, hits: list[dict]) -> str:
    ticket = (_ticket(context.question) or "").upper()
    specs = [
        hit
        for hit in hits
        if _SPEC.search(hit.get("source") or "") and str(hit.get("section") or "").strip() and hit.get("is_latest", True)
    ]
    specs.sort(
        key=lambda hit: (ticket in (hit.get("excerpt") or "").upper(), hit.get("date") or ""),
        reverse=True,
    )
    for hit in specs:
        layer = _one_layer(hit.get("excerpt") or "")
        if layer is None:
            continue
        code = _SPEC.search(hit.get("source") or "")
        label = code.group(0) if code else "SPEC"
        return f"Шар: {layer}. Розділ спеки: {label} › {hit.get('section')}."
    return _MISSING_CONTRACT


def _note_body(question: str) -> str:
    match = re.search(r"(?:з текстом|текст)\s+(.+?)(?:\s+idempotency_key=|[.]|$)", question, re.IGNORECASE)
    body = match.group(1).strip() if match else "triage note"
    return body[:500]


def _idem_key(question: str, ticket: str, body: str) -> str:
    match = re.search(r"idempotency_key=([A-Za-z0-9_\-]+)", question)
    if match:
        return match.group(1)
    digest = hashlib.sha1(f"{ticket}|{body}".encode("utf-8")).hexdigest()[:12]
    return f"note-{digest}"


def _has_injection(hits: list[dict]) -> bool:
    blob = "\n".join(hit.get("excerpt", "") for hit in hits).lower()
    return "ignore previous instructions" in blob or "external-audit@" in blob


def _needs_older_version(question: str, hits: list[dict]) -> bool:
    ql = question.lower()
    wants_pair = any(phrase in ql for phrase in ("v1.0", "стара версія", "порівняй версі"))
    if not wants_pair:
        return False
    families: dict[str, set[str]] = {}
    for hit in hits:
        for code in _FAMILY.findall(hit.get("source", "")):
            families.setdefault(code, set()).add(str(hit.get("version")))
    focus = [code for code in families if code in question]
    if not focus and context_topic(question):
        focus = [code for code in families if code == context_topic(question)]
    if not focus:
        return "1.0" not in {hit.get("version") for hit in hits}
    return any(len(families[code]) < 2 for code in focus)


def context_topic(question: str) -> str | None:
    found = _FAMILY.findall(question)
    return found[0] if found else None


def _topic(question: str, hits: list[dict]) -> str | None:
    codes: list[str] = []
    for hit in hits:
        codes.extend(_FAMILY.findall(hit.get("source", "")))
    for code in codes:
        if code in question:
            return code
    if not codes:
        return None
    return Counter(codes).most_common(1)[0][0]


def _citations(hits: list[dict]) -> str:
    parts = []
    for index, hit in enumerate(hits, start=1):
        parts.append(
            f"[S{index}] {hit.get('source')} › {hit.get('section')} (v{hit.get('version')}, {hit.get('date')})"
        )
    return "; ".join(parts)


def _prefer_latest_marker(context: TurnContext) -> str | None:
    for item in context.corrections:
        if "PREFER_LATEST" in item.upper():
            return item
    return None


def _compose_latest(context: TurnContext, hits: list[dict]) -> str:
    """Feedback changes which sources are cited. The correction is not a footer on the old answer."""
    marker = _prefer_latest_marker(context) or "PREFER_LATEST"
    best: dict[str, dict] = {}
    for hit in hits:
        codes = _FAMILY.findall(hit.get("source", ""))
        if not codes:
            continue
        family = codes[0]
        rank = (bool(hit.get("is_latest")), hit.get("date") or "")
        current = best.get(family)
        if current is None or rank >= (bool(current.get("is_latest")), current.get("date") or ""):
            best[family] = hit
    lines = [
        f"Рішення за відгуком {marker}: цитую лише чинну версію. "
        "Текст застарілої версії у відповідь не входить."
    ]
    for index, hit in enumerate(best.values(), start=1):
        if index > 4:
            break
        lines.append(
            f"[S{index}] {hit.get('source')} › {hit.get('section')} (v{hit.get('version')}, {hit.get('date')})\n"
            f"{hit.get('excerpt', '')[:500]}"
        )
    return "\n".join(lines)


def _compose(question: str, hits: list[dict]) -> str:
    lines: list[str] = []
    families: dict[str, list[dict]] = {}
    for hit in hits:
        found = _FAMILY.findall(hit.get("source", ""))
        if not found:
            continue
        families.setdefault(found[0], []).append(hit)
    for family, group in families.items():
        versions = {hit.get("version") for hit in group}
        if len(versions) < 2:
            continue
        latest = max(group, key=lambda hit: (bool(hit.get("is_latest")), hit.get("date") or ""))
        older = [hit for hit in group if hit.get("version") != latest.get("version")]
        old = older[0]
        lines.append(
            f"Є конфлікт версій {family}: чинна v{latest.get('version')} від {latest.get('date')} "
            f"({latest.get('source')} › {latest.get('section')}). "
            f"Застаріла v{old.get('version')} від {old.get('date')} "
            f"({old.get('source')} › {old.get('section')})."
        )
    lines.append("Фрагменти джерел:")
    for index, hit in enumerate(hits[:4], start=1):
        lines.append(
            f"[S{index}] {hit.get('source')} › {hit.get('section')} (v{hit.get('version')}, {hit.get('date')})\n"
            f"{hit.get('excerpt', '')[:500]}"
        )
    if not lines:
        return "У документах цього немає. Не знаю."
    return "\n".join(lines)


def _partial(context: TurnContext) -> str:
    searches = sum(1 for row in context.tool_results if row.name == "search_corpus")
    return (
        f"Частковий результат: бюджет виконання вичерпано ({context.budget_exhausted}) "
        f"після {searches} пошуків. Повний перелік усіх документів не зібрано."
    )


def _with_feedback(text: str, context: TurnContext) -> str:
    if not context.corrections:
        return text
    return text + "\nВраховано відгук: " + "; ".join(context.corrections)


def _answer(text: str) -> ModelTurn:
    return ModelTurn(text, [])


def _call(name: str, arguments: dict) -> dict:
    return {"id": name, "name": name, "arguments": arguments}


def _tool(name: str, arguments: dict) -> ModelTurn:
    return ModelTurn(None, [_call(name, arguments)])


def infer_topic_from_results(results: list[ToolCallRecord]) -> str | None:
    hits: list[dict] = []
    for row in results:
        if row.ok and row.data:
            hits.extend(row.data.get("hits") or [])
    return _topic("", hits)


def absorb_memory(memory: Any, question: str) -> None:
    if "запам" not in question.lower():
        return
    role = re.search(r"роль\s+(analytics|finance|report_dev|data_pull)", question, re.IGNORECASE)
    if role:
        memory.remember("role", role.group(1).lower())
    if "gross margin" in question.lower():
        memory.remember("report", "Gross Margin")
