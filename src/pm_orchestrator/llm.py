"""Structured output and tool calling over the OpenAI Chat Completions API."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import dotenv
import openai

from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.cross_review import observe_model
from pydantic import Field, ValidationError

from pm_orchestrator.interfaces import LLMChatResponse, OrchestratorError, TModel, ToolCallRequest
from pm_orchestrator.models import ReviewReport, StrictModel


def output_schema(schema: type[TModel]) -> dict[str, Any]:
    """The model never supplies host attribution, completion or assurance labels."""
    result = schema.model_json_schema()
    if issubclass(schema, ReviewReport):
        for field in ("author_models", "model_identity", "reviewed_attempts", "execution_complete"):
            result["properties"].pop(field, None)
        definitions = result.get("$defs", {})
        definitions.pop("ModelIdentity", None)
        definitions.get("CriterionStatus", {}).get("properties", {}).pop("assurance", None)
    return result


class OpenAIConfig(StrictModel):
    api_key: str = Field(repr=False, min_length=1)
    base_url: str | None = None
    model: str = "gpt-4.1-mini"
    timeout_seconds: float = Field(default=90.0, gt=0, allow_inf_nan=False)
    max_retries: int = Field(default=2, ge=0)
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def from_env(cls, env_file: Path | str | None = None, *,
                 fallback_file: Path | None = None) -> OpenAIConfig:
        # A server can host multiple app instances with independent workspace credentials.
        values = dotenv.dotenv_values(env_file if env_file is not None else Path.cwd() / '.env')

        def setting(name: str) -> str:
            return (os.environ.get(name, values.get(name)) or '').strip()

        api_key = setting('OPENAI_API_KEY')
        if not api_key and fallback_file and fallback_file != env_file:
            # Fall back as a unit. Never pair the startup key with a target's URL.
            return cls.from_env(fallback_file)
        if not api_key:
            raise OrchestratorError("请在环境变量或 .env 中设置 OPENAI_API_KEY。")
        settings: dict[str, Any] = {}
        for variable, field in (
            ("OPENAI_MODEL", "model"),
            ("OPENAI_TIMEOUT_SECONDS", "timeout_seconds"),
            ("OPENAI_MAX_RETRIES", "max_retries"),
        ):
            value = setting(variable)
            if value:
                settings[field] = value
        return cls(api_key=api_key, base_url=setting('OPENAI_BASE_URL') or None, **settings)


def _unsupported_response_format(exc: openai.APIError) -> bool:
    if getattr(exc, "status_code", None) not in {None, 400, 404, 415, 422, 500, 501}:
        return False
    detail = f"{exc} {exc.body}".lower().replace("_", " ")
    return any(word in detail for word in ("response format", "json object", "json mode")) or (
        "no endpoints" in detail and "requested parameters" in detail
    )


def _parse_json(text: str, schema: type[TModel]) -> TModel:
    source = text.strip()
    try:
        return schema.model_validate_json(source)
    except ValidationError as exc:
        # A syntactically valid response that fails the schema needs correction in full.
        if exc.errors()[0]["type"] != "json_invalid":
            raise
        original_error = exc

    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", source, re.IGNORECASE | re.DOTALL)
    if fenced:
        return schema.model_validate_json(fenced.group(1))

    # raw_decode finds the actual end even for nested objects or braces inside strings.
    decoder = json.JSONDecoder()
    for start in re.finditer(r"[\[{]", source):
        try:
            _, end = decoder.raw_decode(source, start.start())
        except json.JSONDecodeError:
            if start.start() == 0:
                raise original_error
            continue
        return schema.model_validate_json(source[start.start():end])
    raise original_error


def _message(response: Any) -> Any:
    if not response.choices or response.choices[0].message is None:
        raise OrchestratorError("Chat Completions 返回了空 choices 或缺失的 message。")
    return response.choices[0].message


class OpenAICompatibleClient:
    def __init__(self, config: OpenAIConfig, client: Any | None = None) -> None:
        self.config = config
        if client is None:
            base_url = config.base_url
            if base_url is None and "OPENAI_BASE_URL" in os.environ:
                # The SDK rereads even an empty environment variable if given None.
                base_url = "https://api.openai.com/v1"
            client = openai.OpenAI(
                api_key=config.api_key,
                base_url=base_url,
                timeout=config.timeout_seconds,
                max_retries=config.max_retries,
                default_headers=config.extra_headers,
            )
        self.client = client

    def complete_json(
        self, messages: list[dict[str, Any]], schema: type[TModel], *,
        model: str | None = None, temperature: float = 0.2, reasoning_effort: str | None = None,
    ) -> TModel:
        instruction = "仅输出一个符合以下 JSON Schema 的 JSON 值：\n" + json.dumps(
            output_schema(schema), ensure_ascii=False
        )
        history = list(messages)
        if history and history[0]["role"] == "system" and isinstance(history[0].get("content"), str):
            history[0] = {**history[0], "content": history[0]["content"] + "\n" + instruction}
        else:
            history.insert(0, {"role": "system", "content": instruction})
        options: dict[str, Any] = {
            "model": model or self.config.model,
            **({"reasoning_effort": reasoning_effort} if reasoning_effort else {"temperature": temperature}),
            "response_format": {"type": "json_object"},
        }
        for attempt in range(2):
            checkpoint()
            try:
                response = self.client.chat.completions.create(messages=history, **options)
            except openai.APIError as exc:
                if "response_format" not in options or not _unsupported_response_format(exc):
                    raise
                del options["response_format"]
                response = self.client.chat.completions.create(messages=history, **options)
            checkpoint()
            observe_model(getattr(response, "model", None))
            content = _message(response).content or ""
            try:
                return _parse_json(content, schema)
            except ValidationError as exc:
                if attempt == 1:
                    raise OrchestratorError(f"{schema.__name__} JSON 纠错后仍未通过校验：{exc}") from exc
                history = [*history, {"role": "assistant", "content": content}, {
                    "role": "user", "content": f"上次输出未通过校验，请修正下列错误并重新输出完整 JSON：\n{exc}",
                }]
        raise AssertionError("unreachable")

    def chat_with_tools(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, *,
        model: str | None = None, temperature: float = 0.2, reasoning_effort: str | None = None,
    ) -> LLMChatResponse:
        checkpoint()
        response = self.client.chat.completions.create(
            messages=messages, model=model or self.config.model,
            **({"reasoning_effort": reasoning_effort} if reasoning_effort else {"temperature": temperature}),
            **({"tools": tools} if tools else {}),
        )
        checkpoint()
        observe_model(getattr(response, "model", None))
        message = _message(response)
        calls = []
        for call in getattr(message, "tool_calls", None) or []:
            function = getattr(call, "function", None)
            if not function or not function.name or not call.id:
                raise OrchestratorError("工具调用缺少 function、name 或 id。")
            try:
                args = json.loads(function.arguments)
            except (TypeError, ValueError) as exc:
                raise OrchestratorError(f"工具 {function.name} 的 arguments 不是有效 JSON：{exc}") from exc
            if not isinstance(args, dict):
                raise OrchestratorError(f"工具 {function.name} 的 arguments 必须是 JSON 对象。")
            calls.append(ToolCallRequest(id=call.id, name=function.name, arguments=args))
        usage = getattr(response, "usage", None)
        if usage is None:
            counters = {}
        elif hasattr(usage, "model_dump"):
            counters = usage.model_dump()
        else:
            counters = usage if isinstance(usage, dict) else vars(usage)
        return LLMChatResponse(
            content=message.content or "", tool_calls=calls, model=getattr(response, "model", "") or "",
            usage={key: value for key, value in counters.items() if type(value) is int},
        )
