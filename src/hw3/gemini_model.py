"""Gemini tool calling for the HW3 loop. The model selects tools. The loop still executes them."""

from __future__ import annotations

import base64
from typing import Any

from google import genai
from google.genai import types

from src.hw2.llm_runtime import resolve_gemini_model
from src.hw3.model_select import gemini_key
from src.hw3.policy import ModelTurn


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if hasattr(value, "items") and not isinstance(value, (str, bytes)):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def capture_function_part(part: Any) -> dict[str, Any]:
    """JSON-safe copy of a functionCall part, including thought_signature and sibling fields.

    Gemini 3.5 rejects the next request when a replayed functionCall drops thought_signature.
    """
    if hasattr(part, "model_dump"):
        return part.model_dump(mode="json", exclude_none=True)
    function_call = part.function_call
    payload: dict[str, Any] = {
        "function_call": {
            "name": function_call.name,
            "args": _plain(getattr(function_call, "args", None) or {}),
        }
    }
    call_id = getattr(function_call, "id", None)
    if call_id:
        payload["function_call"]["id"] = call_id
    will_continue = getattr(function_call, "will_continue", None)
    if will_continue is not None:
        payload["function_call"]["will_continue"] = will_continue
    signature = getattr(part, "thought_signature", None)
    if isinstance(signature, bytes):
        payload["thought_signature"] = base64.b64encode(signature).decode("ascii")
    elif isinstance(signature, str) and signature:
        payload["thought_signature"] = signature
    thought = getattr(part, "thought", None)
    if thought is not None:
        payload["thought"] = thought
    return payload


def _provider_usage(usage: Any) -> tuple[int, int] | None:
    """Prompt and output tokens from Gemini. Output includes thinking tokens when billed."""
    if usage is None:
        return None
    prompt = getattr(usage, "prompt_token_count", None)
    candidates = getattr(usage, "candidates_token_count", None)
    if not isinstance(prompt, int) or not isinstance(candidates, int):
        return None
    thoughts = getattr(usage, "thoughts_token_count", None)
    output = candidates + thoughts if isinstance(thoughts, int) and thoughts > 0 else candidates
    return prompt, output


def _declarations(tools: list[dict]) -> list[types.Tool] | None:
    if not tools:
        return None
    declarations = []
    for spec in tools:
        parameters = spec.get("parameters") or {"type": "object", "properties": {}}
        declarations.append(
            types.FunctionDeclaration(
                name=spec["name"],
                description=spec.get("description") or spec["name"],
                parameters_json_schema=parameters,
            )
        )
    return [types.Tool(function_declarations=declarations)]


class GeminiToolModel:
    """Live tool-calling model. Construct with `client=` in tests so no network call is made."""

    def __init__(self, client: Any | None = None, model_name: str | None = None) -> None:
        self._key = gemini_key()
        if client is None and not self._key:
            raise RuntimeError("GEMINI_API_KEY is missing. Put it in .env")
        self.model_name = model_name or resolve_gemini_model(env_var="HW3_MODEL")
        self.name = f"gemini:{self.model_name}"
        self._client = client if client is not None else genai.Client(
            api_key=self._key,
            http_options=types.HttpOptions(timeout=120_000),
        )

    def __repr__(self) -> str:
        return f"GeminiToolModel(model={self.model_name})"

    def complete(self, messages: list[dict], tools: list[dict], *, context: Any = None) -> ModelTurn:
        del context
        try:
            response = self._client.models.generate_content(
                model=self.model_name,
                contents=self._contents(messages),
                config=types.GenerateContentConfig(
                    system_instruction=self._system(messages),
                    temperature=0,
                    tools=_declarations(tools),
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                ),
            )
        except Exception as exc:  # noqa: BLE001
            text = self._redact(f"ERROR: model call failed: {type(exc).__name__}: {exc}")
            return ModelTurn(text, [])
        return self._parse(response)

    def _system(self, messages: list[dict]) -> str:
        parts = [message.get("content") or "" for message in messages if message.get("role") == "system"]
        return "\n\n".join(part for part in parts if part)

    def _contents(self, messages: list[dict]) -> list[types.Content]:
        contents: list[types.Content] = []
        for message in messages:
            role = message.get("role")
            if role == "system":
                continue
            tool_calls = message.get("tool_calls") or []
            if tool_calls:
                parts = [self._replay_call(call) for call in tool_calls]
                contents.append(types.Content(role="model", parts=parts))
                continue
            if role == "tool":
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=message.get("name") or "tool",
                                    response={"result": message.get("content") or ""},
                                )
                            )
                        ],
                    )
                )
                continue
            text = message.get("content") or ""
            gemini_role = "model" if role == "assistant" else "user"
            contents.append(types.Content(role=gemini_role, parts=[types.Part(text=text)]))
        if not contents:
            contents.append(types.Content(role="user", parts=[types.Part(text=".")]))
        return contents

    def _parse(self, response: Any) -> ModelTurn:
        counted = _provider_usage(getattr(response, "usage_metadata", None))
        candidates = getattr(response, "candidates", None) or []
        parts = []
        if candidates and getattr(candidates[0], "content", None) is not None:
            parts = list(candidates[0].content.parts or [])
        calls = []
        texts: list[str] = []
        for part in parts:
            function_call = getattr(part, "function_call", None)
            if function_call is not None and getattr(function_call, "name", None):
                calls.append(
                    {
                        "id": getattr(function_call, "id", None) or function_call.name,
                        "name": function_call.name,
                        "arguments": _plain(getattr(function_call, "args", None) or {}),
                        "provider_part": capture_function_part(part),
                    }
                )
                continue
            text = getattr(part, "text", None)
            if text:
                texts.append(text)
        turn = ModelTurn(self._redact("\n".join(texts)) if texts else None, calls)
        if counted is not None:
            turn.prompt_tokens = counted[0]
            turn.completion_tokens = counted[1]
            turn.usage_source = "provider"
        return turn

    def _replay_call(self, call: dict[str, Any]) -> types.Part:
        recorded = call.get("provider_part")
        if recorded:
            return types.Part.model_validate(recorded)
        return types.Part(
            function_call=types.FunctionCall(
                name=call["name"],
                args=_plain(call.get("arguments") or {}),
            )
        )

    def _redact(self, text: str) -> str:
        if self._key and self._key in text:
            return text.replace(self._key, "[redacted]")
        return text


