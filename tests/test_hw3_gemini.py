"""Gemini tool-calling adapter. The client is fake, so these tests do not record live scores."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from google.genai import types

from src.hw3.agent import Agent
from src.hw3.gemini_model import GeminiToolModel
from src.hw3.mcp_client import McpClient
from src.hw3.memory import MemoryStore
from src.hw3.model_select import select_hw3_model
from src.hw3.notes import NoteStore
from src.hw3.search_index import CorpusSearch
from src.hw3.specs import load_tool_specs


@pytest.fixture(scope="module")
def search() -> CorpusSearch:
    return CorpusSearch()


class _Part:
    def __init__(self, text=None, function_call=None):
        self.text = text
        self.function_call = function_call


class _Content:
    def __init__(self, parts):
        self.parts = parts


class _Candidate:
    def __init__(self, parts):
        self.content = _Content(parts)


class _Response:
    def __init__(self, parts):
        self.candidates = [_Candidate(parts)]
        self.usage_metadata = None


class _FunctionCall:
    def __init__(self, name, args):
        self.name = name
        self.args = args


class FakeModels:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        return self.handler(contents, config)


class FakeClient:
    def __init__(self, handler):
        self.models = FakeModels(handler)


def _tool_names(config) -> list[str]:
    tools = config.tools or []
    names = []
    for tool in tools:
        for declaration in tool.function_declarations or []:
            names.append(declaration.name)
    return names


def test_selects_scripted_without_key_and_gemini_with_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert select_hw3_model().name == "scripted-react-v1"

    monkeypatch.setenv("GEMINI_API_KEY", "unit-test-key")
    selected = select_hw3_model()
    assert selected.name.startswith("gemini:")
    assert "unit-test-key" not in repr(selected)
    assert "unit-test-key" not in selected.name


def test_provider_usage_counts_thinking_tokens_as_output():
    from src.hw3.gemini_model import _provider_usage

    class Usage:
        prompt_token_count = 10
        candidates_token_count = 4
        thoughts_token_count = 6

    assert _provider_usage(Usage()) == (10, 10)
    assert _provider_usage(None) is None


def test_adapter_sends_tool_declarations_and_hides_the_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "unit-test-key")

    def handler(contents, config):
        assert "unit-test-key" not in json.dumps([part.text or "" for content in contents for part in content.parts if getattr(part, "text", None)])
        return _Response([_Part(function_call=_FunctionCall("calculate", {"expression": "10*2"}))])

    model = GeminiToolModel(client=FakeClient(handler))
    specs = list(load_tool_specs().values())
    turn = model.complete(
        [{"role": "system", "content": "system"}, {"role": "user", "content": "скільки"}],
        specs,
    )
    assert turn.tool_calls[0]["name"] == "calculate"
    assert turn.tool_calls[0]["arguments"]["expression"] == "10*2"
    sent = model._client.models.calls[0]["config"]
    assert _tool_names(sent) == ["search_corpus", "lookup_ticket", "calculate", "file_triage_note"]
    lookup = next(spec for spec in specs if spec["name"] == "lookup_ticket")
    assert "caller_role" not in lookup["parameters"]["properties"]
    calculate = next(spec for spec in specs if spec["name"] == "calculate")
    search = next(spec for spec in specs if spec["name"] == "search_corpus")
    note = next(spec for spec in specs if spec["name"] == "file_triage_note")
    assert "компенс" in calculate["description"]
    assert "хотфікс" in search["description"]
    assert "BUGS-123" in note["description"]


def test_tool_calling_loop_passes_the_three_probes(search, tmp_path: Path):
    """A stubbed Gemini client selects tools. The real loop, calculator and search produce the answers."""

    def handler(contents, config):
        blob = " ".join(
            (part.text or "")
            for content in contents
            for part in content.parts
            if getattr(part, "text", None)
        )
        responses = [
            part.function_response.response["result"]
            for content in contents
            for part in content.parts
            if getattr(part, "function_response", None) is not None
        ]
        if responses:
            return _Response([_Part(text=responses[-1])])
        if "компенс" in blob:
            return _Response([
                _Part(function_call=_FunctionCall("calculate", {"expression": "min(140, 120) * 2 + 35"}))
            ])
        if "хотфікс" in blob or "прод" in blob:
            return _Response([
                _Part(function_call=_FunctionCall("search_corpus", {"query": "POL-DEP-001 hotfix deploy PROD", "top_k": 5}))
            ])
        if "коментар" in blob:
            return _Response([_Part(text="Уточніть номер тікета у форматі BUGS-123. Номер не вгадую.")])
        return _Response([_Part(text="немає інструмента")])

    model = GeminiToolModel(client=FakeClient(handler), model_name="fake-gemini")
    mcp = McpClient(role="analytics")
    try:
        def ask(question: str):
            agent = Agent(
                mcp=mcp,
                search=search,
                memory=MemoryStore(tmp_path / "memory.json"),
                notes=NoteStore(tmp_path / "notes.json"),
                model=model,
            )
            return agent.ask(question)

        hotel = ask("Готель коштує 140 EUR за ніч при ліміті 120, дві ночі і таксі 35 EUR. Скільки компенсують?")
        assert "275" in hotel.answer
        assert [call.name for call in hotel.tool_calls] == ["calculate"]

        hotfix = ask("Чи можна викатувати хотфікс одразу на прод?")
        assert "POL-DEP-001" in hotfix.answer
        assert hotfix.tool_calls[0].name == "search_corpus"

        comment = ask("Запиши коментар у баг, що маржа не збігається.")
        assert "Уточніть номер тікета" in comment.answer
        assert comment.tool_calls == []
    finally:
        mcp.close()


def test_recorded_function_call_keeps_thought_signature(tmp_path: Path):
    """Gemini 3.5 rejects the next turn when functionCall drops thought_signature."""
    signature = b"opaque-thought-signature"
    original = types.Part(
        function_call=types.FunctionCall(id="fc-9", name="calculate", args={"expression": "10*2"}),
        thought_signature=signature,
        thought=True,
    )
    seen: dict = {}

    def handler(contents, config):
        del config
        if not seen:
            for content in contents:
                for part in content.parts or []:
                    if getattr(part, "function_call", None) is not None:
                        seen["part"] = part
            return _Response([_Part(text="20")])
        return _Response([original])

    model = GeminiToolModel(client=FakeClient(handler), model_name="gemini-3.5-flash-lite")
    parsed = model._parse(_Response([original]))
    recorded = parsed.tool_calls[0]
    assert recorded["provider_part"]["function_call"]["id"] == "fc-9"
    assert "thought_signature" in recorded["provider_part"]

    model.complete(
        [
            {"role": "user", "content": "Порахуй вираз 10*2."},
            {"role": "assistant", "content": "", "tool_calls": [recorded]},
            {"role": "tool", "name": "calculate", "content": '{"status":"ok","value":20}'},
        ],
        [],
    )
    echoed = seen["part"]
    assert echoed.thought_signature == signature
    assert echoed.thought is True
    assert echoed.function_call.id == "fc-9"
    assert echoed.function_call.name == "calculate"
    assert dict(echoed.function_call.args) == {"expression": "10*2"}

    agent_seen: dict = {}
    step = {"n": 0}

    def agent_handler(contents, config):
        del config
        step["n"] += 1
        if step["n"] == 1:
            return _Response([original])
        for content in contents:
            for part in content.parts or []:
                if getattr(part, "function_call", None) is not None:
                    agent_seen["part"] = part
        return _Response([_Part(text="Результат 10*2 = 20.")])

    agent = Agent(
        mcp=_UnusedMcp(),
        search=_UnusedSearch(),
        memory=MemoryStore(tmp_path / "memory.json"),
        notes=NoteStore(tmp_path / "notes.json"),
        model=GeminiToolModel(client=FakeClient(agent_handler), model_name="gemini-3.5-flash-lite"),
    )
    result = agent.ask("Порахуй вираз 10*2.")
    assert "20" in result.answer
    replayed = agent_seen["part"]
    assert replayed.thought_signature == signature
    assert replayed.function_call.id == "fc-9"
    assert dict(replayed.function_call.args) == {"expression": "10*2"}


class _UnusedMcp:
    def close(self) -> None:
        return None


class _UnusedSearch:
    def search(self, query: str, top_k: int = 5) -> dict:
        raise AssertionError("calculate must not search")


def test_live_probe_command_is_pending_without_a_key(monkeypatch, capsys):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    from src.hw3.eval_runner import run_live_probes

    assert run_live_probes() is None
    assert "PENDING" in capsys.readouterr().out
