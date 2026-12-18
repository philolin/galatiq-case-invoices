"""Provider-neutral LLM access with record/replay.

Messages are plain dicts so a request can be hashed. Modes:
  live    call a hosted model: xAI Grok (XAI_API_KEY) or Google Gemini (GEMINI_API_KEY, free tier)
  record  live, and save every request/response pair under fixtures/llm/
  replay  answer only from fixtures/llm/; a request with no recording raises CassetteMiss
  off     no LLM; the pipeline runs its deterministic paths only
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

DEFAULT_MODEL = "grok-4.3"
# its free-tier daily quota fits a full recording run; gemini-3.5-flash allows 20 requests a day
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
T = TypeVar("T", bound=BaseModel)
CASSETTE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "llm"


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str
    # Opaque provider data that must be sent back with the call, such as Gemini's thought signature.
    extra: dict | None = None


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
    @property
    def label(self) -> str: ...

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
                format_type=chat_pb2.FormatType.FORMAT_TYPE_JSON_SCHEMA, schema=json.dumps(schema)
            )
        response = _with_backoff(lambda: self.client.chat.create(**kwargs).sample())
        return Reply(
            content=response.content or "",
            model=self.model,
            tool_calls=[
                ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments) for tc in response.tool_calls
            ],
        )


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
        msg.tool_calls.append(
            chat_pb2.ToolCall(id=tc["id"], function=chat_pb2.FunctionCall(name=tc["name"], arguments=tc["arguments"]))
        )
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
            time.sleep(base_delay * 2**attempt)


class GeminiLLM:
    """Google Gemini through its OpenAI-compatible endpoint, using only the standard library.
    The free tier needs no card, so this is the no-cost way to run and record the live path."""

    def __init__(self, model: str | None = None, api_key: str | None = None, timeout: float = 120.0):
        self.model = model or os.environ.get("GEMINI_MODEL", GEMINI_DEFAULT_MODEL)
        self.label = f"gemini:{self.model}"
        self.api_key = api_key or os.environ["GEMINI_API_KEY"]
        self.timeout = timeout

    def complete(self, messages: list[dict], tools: list[Tool] | None = None, schema: dict | None = None) -> Reply:
        body: dict[str, Any] = {"model": self.model, "temperature": 0, "messages": [_to_openai(m) for m in messages]}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in tools
            ]
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "output", "schema": schema}}
        try:
            data = self._post(body)
        except _BadRequest:
            if not schema:
                raise
            # The endpoint rejects some JSON Schema features. Fall back to JSON mode with the schema in the prompt;
            # `structured` still validates the answer and retries.
            body["response_format"] = {"type": "json_object"}
            body["messages"] = body["messages"] + [
                {"role": "user", "content": "Answer with JSON matching this schema:\n" + json.dumps(schema)}
            ]
            data = self._post(body)
        msg = data["choices"][0]["message"]
        return Reply(
            content=msg.get("content") or "",
            model=data.get("model") or self.model,
            tool_calls=[
                ToolCall(
                    id=tc.get("id") or f"call_{i}",
                    name=tc["function"]["name"],
                    arguments=tc["function"].get("arguments") or "{}",
                    extra=tc.get("extra_content"),
                )
                for i, tc in enumerate(msg.get("tool_calls") or [])
            ],
        )

    def _post(self, body: dict, attempts: int = 5) -> dict:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            GEMINI_URL,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
        )
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:500]
                if e.code == 400:
                    raise _BadRequest(detail) from e
                if e.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                    raise LLMError(f"HTTP {e.code}: {detail}") from e
                # The free tier allows only a few requests a minute, so wait out a 429. Gemini puts the wait in the body
                # ("retryDelay": "17s"); a wait of hours means the daily quota is spent, so fail now instead.
                m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', detail)
                wait = float(m.group(1)) if m else float(e.headers.get("Retry-After") or 0) or 5 * 2**attempt
                if wait > 300:
                    raise LLMError(f"HTTP {e.code}: quota exhausted, retry in {wait:.0f}s: {detail}") from e
                time.sleep(wait + 1)
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt == attempts - 1:
                    raise LLMError(f"network: {e}") from e
                time.sleep(2**attempt)
        raise LLMError("unreachable")


class _BadRequest(LLMError):
    pass


def _to_openai(m: dict) -> dict:
    if m["role"] == "assistant" and m.get("tool_calls"):
        return {
            "role": "assistant",
            "content": m.get("content") or None,
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                    **({"extra_content": tc["extra"]} if tc.get("extra") else {}),
                }
                for tc in m["tool_calls"]
            ],
        }
    if m["role"] == "tool":
        return {"role": "tool", "content": m["content"], "tool_call_id": m.get("tool_call_id")}
    return {"role": m["role"], "content": m.get("content") or ""}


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
        if path.exists():
            # Record mode reuses what is already recorded, so an interrupted recording run resumes where it stopped.
            self.hits += 1
            return Reply.model_validate(json.loads(path.read_text())["reply"])
        if self.inner is None:
            self.misses.append(key)
            raise CassetteMiss(key)
        reply = self.inner.complete(messages, tools, schema)
        self.directory.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "key": key,
                    "model": reply.model,
                    "request": {"messages": messages, "tools": [t.name for t in tools or []]},
                    "reply": reply.model_dump(),
                },
                indent=2,
                default=str,
            )
        )
        return reply


PROVIDERS: dict[str, tuple[str, Callable[[], LLM]]] = {
    "xai": ("XAI_API_KEY", XaiLLM),
    "gemini": ("GEMINI_API_KEY", GeminiLLM),
}


def _provider() -> str | None:
    """LLM_PROVIDER picks one explicitly; otherwise the first provider whose key is set."""
    if os.environ.get("LLM_PROVIDER"):
        return os.environ["LLM_PROVIDER"]
    return next((name for name, (env, _) in PROVIDERS.items() if os.environ.get(env)), None)


def make_llm(mode: str, cassette_dir: Path = CASSETTE_DIR) -> LLM | None:
    """auto: live if a provider key is set, else replay if recordings exist, else off."""
    provider = _provider()
    if mode == "auto":
        if provider:
            mode = "live"
        elif cassette_dir.exists() and any(cassette_dir.glob("*.json")):
            mode = "replay"
        else:
            mode = "off"
    if mode == "off":
        return None
    if mode == "replay":
        return Cassette(cassette_dir)
    if provider not in PROVIDERS:
        raise SystemExit(
            f"--llm={mode} needs XAI_API_KEY or GEMINI_API_KEY (or LLM_PROVIDER set to one of {sorted(PROVIDERS)})"
        )
    live = PROVIDERS[provider][1]()
    return Cassette(cassette_dir, inner=live) if mode == "record" else live


def _json_payload(content: str) -> str:
    s = content.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[s.find("{") :] if "{" in s else s
    start, end = s.find("{"), s.rfind("}")
    return s[start : end + 1] if start != -1 and end != -1 else s


def structured(llm: LLM, messages: list[dict], shape: type[T], max_retries: int = 2) -> tuple[T, int]:
    """Ask for JSON matching `shape`; on a validation error, show the model its errors and ask again."""
    messages = list(messages)
    schema = shape.model_json_schema()
    for attempt in range(max_retries + 1):
        reply = llm.complete(messages, schema=schema)
        try:
            return shape.model_validate_json(_json_payload(reply.content)), attempt
        except ValidationError as e:
            messages += [
                {"role": "assistant", "content": reply.content},
                {
                    "role": "user",
                    "content": f"That JSON failed schema validation:\n{_errors(e)}\nReturn only corrected JSON.",
                },
            ]
    raise StructuredOutputError(f"{shape.__name__}: no valid output after {max_retries + 1} attempts")


def _errors(e: ValidationError) -> str:
    return "\n".join(f"- {'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()[:10])


@dataclass
class ToolAgentResult(Generic[T]):
    output: T
    tool_calls: list[dict]
    retries: int


def run_tool_agent(
    llm: LLM,
    system: str,
    prompt: str,
    tools: dict[str, tuple[Tool, Any]],
    final: Tool,
    shape: type[T],
    max_steps: int = 8,
    max_retries: int = 2,
) -> ToolAgentResult[T]:
    """Tool-use loop. The agent must finish by calling `final`, whose arguments are validated against `shape`.
    Invalid arguments go back to the model as a tool error, up to `max_retries` times."""
    messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    specs = [spec for spec, _ in tools.values()] + [final]
    calls: list[dict] = []
    retries = 0
    for _ in range(max_steps):
        reply = llm.complete(messages, tools=specs)
        messages.append(
            {"role": "assistant", "content": reply.content, "tool_calls": [tc.model_dump() for tc in reply.tool_calls]}
        )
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
                        raise StructuredOutputError(
                            f"{final.name}: invalid arguments after {max_retries} retries"
                        ) from e
                    result = (
                        f"ERROR: arguments failed validation:\n{_errors(e)}\nCall {final.name} again with "
                        "corrected arguments."
                    )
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
