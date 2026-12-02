"""The network-AI entry point (spec/agent.md §Provider / §Shared client).

`call_json` sends each call to ONE provider, chosen per call from settings:

* **router0** — smallTech's OpenAI-compatible LLM gateway
  (`POST {ROUTER0_BASE_URL}/v1/chat/completions`, `Authorization: Bearer <ROUTER0_API_KEY>`),
  used when ROUTER0_BASE_URL and ROUTER0_API_KEY are both set. Implemented here.
* **Anthropic direct** (`anthropic_client`), used otherwise when ANTHROPIC_API_KEY and
  ANTHROPIC_WORKSPACE_ID are both set. Kept as the fallback until production has a router0 token.

With neither configured, `call_json` raises `LLMUnavailable` before any I/O.

router0 structured output is prompt-based, not provider-specific: the system prompt carries the
JSON Schema and asks for one JSON object; the reply text is parsed and checked against the
ORIGINAL schema in Python (`_conform`), with one re-ask. No `response_format`, `tools` or
`tool_choice` is sent: router0's Anthropic adapter does not translate `response_format`, and
current Claude models reject forced tool use. Messages are plain text (router0 rejects
image parts; network AI sends none).

This module also owns the shared types (`LLMResult`, `LLMError`, `LLMUnavailable`) and the
schema helpers (`normalize_schema`, `_conform`) that `anthropic_client` reuses.
Logs never carry a key, CV text or prompt bodies.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx

from src.workshop0.ai import pricing

if TYPE_CHECKING:
    from src.workshop0.config.settings import Settings

CHAT_PATH = "/v1/chat/completions"
REQUEST_ID_HEADER = "x-router0-request-id"
RETRY_STATUSES = frozenset({500, 502, 503, 504})  # one retry; 4xx (incl. 429 budget/rate) never
RETRY_BACKOFF_S = 0.5
DEFAULT_TIMEOUT_S = 30.0  # client default; every call_json passes its own timeout_s
REASK_SUFFIX = "Respond only with a JSON object that matches the schema."
SCHEMA_INSTRUCTIONS = (
    "Output format: reply with exactly one JSON object and nothing else (no prose, no code "
    "fences). It must match this JSON Schema; include every property, use null where a "
    "value is unknown, and add no other keys:"
)


class LLMUnavailable(Exception):
    """Network AI is off (neither router0 nor Anthropic configured). Raised before any I/O."""


class LLMError(Exception):
    """A call failed; `cause` is `timeout` | `connection` (transport failure, no HTTP status) |
    `http_<status>` | `invalid_output` (no schema-valid JSON output after the re-ask)
    | `truncated` (router0 `finish_reason == "length"` / Anthropic `stop_reason == "max_tokens"`).

    `status` and `request_id` (router0 `X-Router0-Request-Id` / Anthropic `request-id`) are set
    when the API answered, so the caller's `ai.call_failed` log can carry them.
    """

    def __init__(
        self,
        cause: str,
        message: str | None = None,
        *,
        status: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message or cause)
        self.cause = cause
        self.status = status
        self.request_id = request_id


@dataclass(frozen=True)
class LLMResult:
    content: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    latency_ms: int
    model: str


def _settings() -> Settings:
    from src.workshop0.config.settings import get_settings

    return get_settings()


def _router0_credentials(settings: Settings) -> tuple[str, str]:
    return settings.router0_api_key.strip(), settings.router0_base_url.strip().rstrip("/")


def router0_configured() -> bool:
    """True only when both ROUTER0_BASE_URL and ROUTER0_API_KEY are non-empty."""
    key, base_url = _router0_credentials(_settings())
    return bool(key) and bool(base_url)


def provider() -> str | None:
    """The provider the next call goes to: "router0", "anthropic", or None (network AI off)."""
    if router0_configured():
        return "router0"
    from src.workshop0.ai import anthropic_client

    return "anthropic" if anthropic_client.is_available() else None


def is_available() -> bool:
    """True when some provider is configured (router0, or the Anthropic key + workspace id)."""
    return provider() is not None


def build_client(settings: Settings, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """An httpx client bound to router0 with the bearer key.

    `transport` is injected by unit tests only (an `httpx.MockTransport`).
    """
    key, base_url = _router0_credentials(settings)
    return httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {key}"},
        timeout=DEFAULT_TIMEOUT_S,
        transport=transport,
    )


_lock = threading.Lock()
_client: httpx.Client | None = None
_client_fingerprint: tuple[str, str] | None = None


def get_client() -> httpx.Client:
    """Process-cached router0 `build_client(get_settings())`, keyed on (key, base URL) so a
    settings swap (tests rebuild the settings singleton) never reuses a stale client."""
    global _client, _client_fingerprint
    settings = _settings()
    fingerprint = _router0_credentials(settings)
    with _lock:
        if _client is None or _client_fingerprint != fingerprint:
            _client = build_client(settings)
            _client_fingerprint = fingerprint
        return _client


def reset_client() -> None:
    """Drop the cached router0 AND Anthropic clients (tests that override settings)."""
    global _client, _client_fingerprint
    with _lock:
        _client = None
        _client_fingerprint = None
    from src.workshop0.ai import anthropic_client

    anthropic_client.reset_client()


# --------------------------------------------------------------------------- strict schema
#
# Anthropic structured outputs (`output_config.format = json_schema`) accept only a subset of
# JSON Schema, verified against the live API (claude-sonnet-5-5 / claude-haiku-5-5); router0
# calls show the model the same normalised schema in the prompt:
#   * every object MUST carry `additionalProperties: false` (a schema value is rejected);
#   * arrays reject `maxItems`, `uniqueItems`, and `minItems` other than 0/1;
#   * numbers/integers reject `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`,
#     `multipleOf`;
#   * strings accept only a fixed `format` set;
#   * an `enum` next to a list `type` (e.g. `["string", "null"]`) is rejected.
# `normalize_schema` rewrites a caller's schema into that subset; every constraint it strips is
# then enforced in Python against the ORIGINAL schema by `_conform` (arrays over `maxItems`
# are truncated, any other violation counts as invalid output and triggers the re-ask).

_STRIPPED_KEYWORDS = frozenset(
    {
        "maxItems",
        "uniqueItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minProperties",
        "maxProperties",
    }
)
_SUPPORTED_FORMATS = frozenset(
    {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
)
_SCHEMA_MAPS = ("properties", "$defs", "definitions")
_SCHEMA_LISTS = ("anyOf", "allOf", "oneOf", "prefixItems")


def _is_object_schema(schema: dict[str, Any]) -> bool:
    kind = schema.get("type")
    return kind == "object" or (isinstance(kind, list) and "object" in kind) or "properties" in schema


def normalize_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """A deep copy of `schema` rewritten into the structured-outputs subset (never mutates)."""
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _STRIPPED_KEYWORDS:
            continue
        if key == "minItems" and value not in (0, 1):
            continue
        if key == "format" and value not in _SUPPORTED_FORMATS:
            continue
        if key == "additionalProperties":
            continue  # always re-set below for objects
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: normalize_schema(sub) if isinstance(sub, dict) else sub for name, sub in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [normalize_schema(sub) if isinstance(sub, dict) else sub for sub in value]
        elif key == "items" and isinstance(value, dict):
            out[key] = normalize_schema(value)
        else:
            out[key] = value
    if "enum" in out and isinstance(out.get("type"), list):
        del out["type"]  # the enum alone pins the allowed values (incl. a literal null)
    if _is_object_schema(out):
        out["additionalProperties"] = False
    return out


strict_schema = normalize_schema  # backwards-compatible alias


_JSON_TYPES: dict[str, Any] = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


class _Invalid(Exception):
    """Parsed output does not conform to the caller's schema."""


def _resolve(ref: str, root: dict[str, Any]) -> dict[str, Any]:
    node: Any = root
    if not ref.startswith("#/"):
        raise _Invalid(f"unsupported $ref {ref}")
    for part in ref[2:].split("/"):
        node = node.get(part) if isinstance(node, dict) else None
    if not isinstance(node, dict):
        raise _Invalid(f"unresolvable $ref {ref}")
    return node


def _conform(value: Any, schema: dict[str, Any], root: dict[str, Any]) -> Any:
    """Validate `value` against the ORIGINAL schema; return it with over-long arrays truncated.

    Covers the keywords callers use (type, enum, const, required, properties, items, anyOf,
    allOf, $ref, array/number/string bounds). Raises `_Invalid` on the first violation.
    """
    if "$ref" in schema:
        return _conform(value, _resolve(schema["$ref"], root), root)
    for sub in schema.get("allOf") or []:
        value = _conform(value, sub, root)
    if "anyOf" in schema or "oneOf" in schema:
        for sub in schema.get("anyOf") or schema.get("oneOf"):
            try:
                value = _conform(value, sub, root)
                break
            except _Invalid:
                continue
        else:
            raise _Invalid("no anyOf branch matched")
    kind = schema.get("type")
    if kind is not None:
        kinds = kind if isinstance(kind, list) else [kind]
        if not any(_JSON_TYPES.get(k, lambda _v: False)(value) for k in kinds):
            raise _Invalid(f"expected {kinds}")
    if "enum" in schema and value not in schema["enum"]:
        raise _Invalid("value not in enum")
    if "const" in schema and value != schema["const"]:
        raise _Invalid("value != const")
    if isinstance(value, dict):
        props: dict[str, Any] = schema.get("properties") or {}
        missing = [k for k in schema.get("required") or [] if k not in value]
        if missing:
            raise _Invalid(f"missing {missing}")
        if schema.get("additionalProperties") is False or props:
            extra = [k for k in value if k not in props]
            if extra:
                raise _Invalid(f"unexpected {extra}")
        value = {k: _conform(v, props[k], root) if k in props else v for k, v in value.items()}
    elif isinstance(value, list):
        if isinstance(schema.get("maxItems"), int):
            value = value[: schema["maxItems"]]
        if len(value) < int(schema.get("minItems") or 0):
            raise _Invalid("too few items")
        if isinstance(schema.get("items"), dict):
            value = [_conform(item, schema["items"], root) for item in value]
        if schema.get("uniqueItems") and len({repr(i) for i in value}) != len(value):
            raise _Invalid("duplicate items")
    elif isinstance(value, str):
        if len(value) < int(schema.get("minLength") or 0):
            raise _Invalid("string too short")
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            raise _Invalid("string too long")
    elif _JSON_TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            raise _Invalid("below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise _Invalid("above maximum")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise _Invalid("not above exclusiveMinimum")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise _Invalid("not below exclusiveMaximum")
        if schema.get("multipleOf") and value % schema["multipleOf"]:
            raise _Invalid("not a multiple")
    return value


def _strip_fences(text: str) -> str:
    """Tolerate a reply wrapped in a Markdown code fence (```json ... ```)."""
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def _json_output(response: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any] | None:
    """The schema-conforming JSON object in the reply text, or None (absent / invalid /
    truncated / filtered)."""
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    if choice.get("finish_reason") in ("length", "content_filter"):
        return None
    message = choice.get("message") or {}
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str):
        return None
    text = _strip_fences(text.strip())
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    try:
        return _conform(parsed, schema, schema)
    except _Invalid:
        return None


def _usage_tokens(response: dict[str, Any]) -> tuple[int, int]:
    usage = response.get("usage") or {}
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def _post(client: httpx.Client, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    """One chat completion with a single retry on transport errors and 5xx; errors -> LLMError."""
    for attempt in (1, 2):
        last = attempt == 2
        try:
            response = client.post(CHAT_PATH, json=body, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            if last:
                raise LLMError("timeout", "router0 request timed out") from exc
        except httpx.TransportError as exc:
            if last:
                raise LLMError("connection", "router0 connection failed") from exc
        else:
            status = response.status_code
            if status < 400:
                try:
                    data = response.json()
                except ValueError:
                    data = None
                if isinstance(data, dict):
                    return data
                raise LLMError("invalid_output", "router0 returned a non-JSON body", status=status)
            if last or status not in RETRY_STATUSES:
                request_id = response.headers.get(REQUEST_ID_HEADER)
                raise LLMError(f"http_{status}", f"router0 HTTP {status}", status=status, request_id=request_id)
        time.sleep(RETRY_BACKOFF_S)
    raise AssertionError("unreachable")


def call_json(
    *,
    system: str,
    user: str,
    tool_name: str,
    input_schema: dict[str, Any],
    model: str,
    max_tokens: int,
    timeout_s: float,
) -> LLMResult:
    """One JSON-output LLM call on the configured provider (see the module docstring).

    Signature and result are identical for both providers. Raises `LLMUnavailable` before any
    I/O when neither is configured, else whatever the provider raises (`LLMError`).
    """
    kwargs = {
        "system": system,
        "user": user,
        "tool_name": tool_name,
        "input_schema": input_schema,
        "model": model,
        "max_tokens": max_tokens,
        "timeout_s": timeout_s,
    }
    chosen = provider()
    if chosen == "router0":
        return router0_call_json(**kwargs)
    if chosen == "anthropic":
        from src.workshop0.ai import anthropic_client

        return anthropic_client.call_json(**kwargs)
    raise LLMUnavailable(
        "network AI unavailable (set ROUTER0_BASE_URL + ROUTER0_API_KEY, "
        "or ANTHROPIC_API_KEY + ANTHROPIC_WORKSPACE_ID)"
    )


def router0_call_json(
    *,
    system: str,
    user: str,
    tool_name: str,
    input_schema: dict[str, Any],
    model: str,
    max_tokens: int,
    timeout_s: float,
) -> LLMResult:
    """One chat completion through router0 returning a schema-valid JSON object (one re-ask
    at most).

    The system message is `system` plus the JSON Schema (`normalize_schema(input_schema)`);
    the user message is `user`. `tool_name` names the output in errors and logs only.
    `content` is the reply text parsed as JSON and checked against the ORIGINAL
    `input_schema` (see `_conform`). Tokens come from the OpenAI-style `usage` and are summed
    over a re-ask; `cost_usd` comes from `pricing.cost_usd(model, ...)`.

    Raises `LLMUnavailable` (before any I/O) when network AI is off, `LLMError` on gateway
    errors (after one retry on transport errors / 5xx) or when the re-ask still yields no
    valid JSON output.
    """
    if not router0_configured():
        raise LLMUnavailable("router0 not configured (ROUTER0_BASE_URL and ROUTER0_API_KEY required)")
    client = get_client()
    schema_text = json.dumps(normalize_schema(input_schema), ensure_ascii=False)
    system_message = f"{system}\n\n{SCHEMA_INSTRUCTIONS}\n{schema_text}"
    prompts = (user, f"{user}\n\n{REASK_SUFFIX}")
    prompt_tokens = completion_tokens = 0
    started = time.monotonic()
    last_finish: str | None = None
    for prompt in prompts:
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_message},
                {"role": "user", "content": prompt},
            ],
        }
        response = _post(client, body, timeout_s)
        used_in, used_out = _usage_tokens(response)
        prompt_tokens += used_in
        completion_tokens += used_out
        choices = response.get("choices") or [{}]
        last_finish = choices[0].get("finish_reason") if isinstance(choices[0], dict) else None
        content = _json_output(response, input_schema)
        if content is not None:
            return LLMResult(
                content=content,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=pricing.cost_usd(model, prompt_tokens, completion_tokens),
                latency_ms=int((time.monotonic() - started) * 1000),
                model=model,
            )
    cause = "truncated" if last_finish == "length" else "invalid_output"
    raise LLMError(cause, f"no valid {tool_name} JSON output after one re-ask")
