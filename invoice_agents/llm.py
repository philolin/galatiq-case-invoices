"""Provider-neutral LLM access with record/replay.

Messages are plain dicts so a request can be hashed. Modes:
  live    call xAI Grok (needs XAI_API_KEY and network)
  record  live, and save every request/response pair under fixtures/llm/
  replay  answer only from fixtures/llm/; a request with no recording raises CassetteMiss
  off     no LLM; the pipeline runs its deterministic paths only
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

DEFAULT_MODEL = "grok-4.3"
T = TypeVar("T", bound=BaseModel)
CASSETTE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "llm"


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str


class Reply(BaseModel):
    content: str = ""
    tool_calls: list[ToolCall] = []
    model: str = ""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]


class CassetteMiss(Exception):
    pass


class StructuredOutputError(Exception):
    pass


class LLMError(Exception):
    """The provider failed after transport retries."""


class LLM(Protocol):
    label: str

    def complete(self, messages: list[dict], tools: list[Tool] | None = None, schema: dict | None = None) -> Reply: ...


def request_key(messages: list[dict], tools: list[Tool] | None, schema: dict | None) -> str:
    payload = {"messages": messages, "tools": [t.__dict__ for t in tools or []], "schema": schema}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:24]


class XaiLLM:
    """xAI Grok through the official xai-sdk (gRPC). The README's `from xai import Grok` snippet predates it."""

    def __init__(self, model: str | None = None, api_key: str | None = None, timeout: float = 60.0):
        from xai_sdk import Client  # imported lazily so offline runs never need the package

        self.model = model or os.environ.get("XAI_MODEL", DEFAULT_MODEL)
        self.label = f"xai:{self.model}"
        self.client = Client(api_key=api_key or os.environ["XAI_API_KEY"], timeout=timeout)

    def complete(self, messages: list[dict], tools: list[Tool] | None = None, schema: dict | None = None) -> Reply:
        from xai_sdk.chat import tool as xai_tool
        from xai_sdk.proto import chat_pb2

        kwargs: dict[str, Any] = {"model": self.model, "messages": [_to_proto(m) for m in messages], "temperature": 0}
        if tools:
            kwargs["tools"] = [xai_tool(t.name, t.description, t.parameters) for t in tools]
        if schema:
            kwargs["response_format"] = chat_pb2.ResponseFormat(
                format_type=chat_pb2.FormatType.FORMAT_TYPE_JSON_SCHEMA, schema=json.dumps(schema))
        response = _with_backoff(lambda: self.client.chat.create(**kwargs).sample())
        return Reply(content=response.content or "", model=self.model, tool_calls=[
            ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments) for tc in response.tool_calls])


def _to_proto(m: dict):
    from xai_sdk.chat import assistant, system, tool_result, user
    from xai_sdk.proto import chat_pb2

    role = m["role"]
    if role == "system":
        return system(m["content"])
    if role == "user":
        return user(m["content"])
    if role == "tool":
        return tool_result(m["content"], tool_call_id=m.get("tool_call_id"))
    msg = assistant(m.get("content") or "")
    for tc in m.get("tool_calls", []):
        msg.tool_calls.append(chat_pb2.ToolCall(id=tc["id"], function=chat_pb2.FunctionCall(name=tc["name"], arguments=tc["arguments"])))
    return msg


def _with_backoff(call, attempts: int = 3, base_delay: float = 1.0):
    """Transport retries only (rate limit, unavailable, timeout). Schema failures are retried by `structured`."""
    import grpc

    retryable = {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.RESOURCE_EXHAUSTED}
    for attempt in range(attempts):
        try:
            return call()
        except grpc.RpcError as e:
            if e.code() not in retryable or attempt == attempts - 1:
                raise LLMError(f"{e.code().name}: {e.details()}") from e
            time.sleep(base_delay * 2 ** attempt)


@dataclass
class Cassette:
    """Wraps a live LLM to record, or stands alone to replay. Keyed by a hash of the full request."""
    directory: Path
    inner: LLM | None = None
    hits: int = 0
    misses: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"record:{self.inner.label}" if self.inner else "replay"

    def complete(self, messages: list[dict], tools: list[Tool] | None = None, schema: dict | None = None) -> Reply:
        key = request_key(messages, tools, schema)
        path = self.directory / f"{key}.json"
        if self.inner is None:
            if not path.exists():
                self.misses.append(key)
                raise CassetteMiss(key)
            self.hits += 1
            return Reply.model_validate(json.loads(path.read_text())["reply"])
        reply = self.inner.complete(messages, tools, schema)
        self.directory.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"key": key, "model": reply.model, "request": {"messages": messages, "tools": [t.name for t in tools or []]},
                                    "reply": reply.model_dump()}, indent=2, default=str))
        return reply


def make_llm(mode: str, cassette_dir: Path = CASSETTE_DIR) -> LLM | None:
    """auto: live if XAI_API_KEY is set, else replay if recordings exist, else off."""
    if mode == "auto":
        if os.environ.get("XAI_API_KEY"):
            mode = "live"
        elif cassette_dir.exists() and any(cassette_dir.glob("*.json")):
            mode = "replay"
        else:
            mode = "off"
    if mode == "off":
        return None
    if mode == "replay":
        return Cassette(cassette_dir)
    live = XaiLLM()
    return Cassette(cassette_dir, inner=live) if mode == "record" else live


def _json_payload(content: str) -> str:
    s = content.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[s.find("{"):] if "{" in s else s
    start, end = s.find("{"), s.rfind("}")
    return s[start:end + 1] if start != -1 and end != -1 else s


def structured(llm: LLM, messages: list[dict], shape: type[T], max_retries: int = 2) -> tuple[T, int]:
    """Ask for JSON matching `shape`; on a validation error, show the model its errors and ask again."""
    messages = list(messages)
    schema = shape.model_json_schema()
    for attempt in range(max_retries + 1):
        reply = llm.complete(messages, schema=schema)
        try:
            return shape.model_validate_json(_json_payload(reply.content)), attempt
        except ValidationError as e:
            messages += [{"role": "assistant", "content": reply.content},
                         {"role": "user", "content": f"That JSON failed schema validation:\n{_errors(e)}\nReturn only corrected JSON."}]
    raise StructuredOutputError(f"{shape.__name__}: no valid output after {max_retries + 1} attempts")


def _errors(e: ValidationError) -> str:
    return "\n".join(f"- {'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()[:10])


@dataclass
class ToolAgentResult(Generic[T]):
    output: T
    tool_calls: list[dict]
    retries: int


def run_tool_agent(llm: LLM, system: str, prompt: str, tools: dict[str, tuple[Tool, Any]],
                                  final: Tool, shape: type[T], max_steps: int = 8, max_retries: int = 2) -> ToolAgentResult[T]:
    """Tool-use loop. The agent must finish by calling `final`, whose arguments are validated against `shape`.
    Invalid arguments go back to the model as a tool error, up to `max_retries` times."""
    messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    specs = [spec for spec, _ in tools.values()] + [final]
    calls: list[dict] = []
    retries = 0
    for _ in range(max_steps):
        reply = llm.complete(messages, tools=specs)
        messages.append({"role": "assistant", "content": reply.content, "tool_calls": [tc.model_dump() for tc in reply.tool_calls]})
        if not reply.tool_calls:
            messages.append({"role": "user", "content": f"Call {final.name} with your decision."})
            continue
        for tc in reply.tool_calls:
            if tc.name == final.name:
                try:
                    return ToolAgentResult(shape.model_validate_json(tc.arguments or "{}"), calls, retries)
                except ValidationError as e:
                    retries += 1
                    if retries > max_retries:
                        raise StructuredOutputError(f"{final.name}: invalid arguments after {max_retries} retries") from e
                    result = f"ERROR: arguments failed validation:\n{_errors(e)}\nCall {final.name} again with corrected arguments."
            elif tc.name in tools:
                try:
                    result = json.dumps(tools[tc.name][1](**json.loads(tc.arguments or "{}")), default=str)
                except Exception as e:  # a bad tool call is reported to the model, not raised
                    result = f"ERROR: {type(e).__name__}: {e}"
                calls.append({"tool": tc.name, "arguments": tc.arguments, "result": result[:500]})
            else:
                result = f"ERROR: unknown tool {tc.name}"
            messages.append({"role": "tool", "content": result, "tool_call_id": tc.id})
    raise StructuredOutputError(f"agent did not call {final.name} within {max_steps} steps")
