"""The Anthropic-direct provider for network AI (spec/agent.md §Provider / §Shared client).

Used by `llm_client.call_json` only when router0 is not configured. Shared types and schema
helpers live in `llm_client` and are re-exported here.

The only module in `src/` that constructs the SDK client. Every request carries the
`anthropic-workspace-id` default header: the key is not workspace-scoped, and without the
header the API returns 400. Network AI is available only when the key AND the workspace id
are non-empty; otherwise `call_json` raises `LLMUnavailable` before any I/O.

Structured output uses `output_config` json_schema (strict mode), NOT a forced tool call:
claude-sonnet-5-5 rejects `tool_choice` `{"type": "tool"}` / `{"type": "any"}` with a 400.

Logs never carry the key, the workspace id, CV text or prompt bodies.
"""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any

import anthropic

from src.workshop0.ai import pricing
from src.workshop0.ai.llm_client import (  # noqa: F401  (re-exported for callers and tests)
    LLMError,
    LLMResult,
    LLMUnavailable,
    _conform,
    _Invalid,
    normalize_schema,
    strict_schema,
)

if TYPE_CHECKING:
    # anthropic>=2 ships its own httpx fork and rejects plain `httpx.Client` objects.
    import httpx2

    from src.workshop0.config.settings import Settings

WORKSPACE_HEADER = "anthropic-workspace-id"
SDK_MAX_RETRIES = 1  # the SDK retries once on connection errors / 408 / 409 / 429 / 5xx
DEFAULT_TIMEOUT_S = 30.0  # client default; every call_json passes its own timeout_s
REASK_SUFFIX = "Respond only with a JSON object that matches the schema."


def _settings() -> Settings:
    from src.workshop0.config.settings import get_settings

    return get_settings()


def _credentials(settings: Settings) -> tuple[str, str]:
    return settings.anthropic_api_key.strip(), settings.anthropic_workspace_id.strip()


def is_available() -> bool:
    """True only when both the key and the workspace id are non-empty."""
    key, workspace = _credentials(_settings())
    return bool(key) and bool(workspace)


def build_client(settings: Settings, http_client: httpx2.Client | None = None) -> anthropic.Anthropic:
    """Construct the SDK client with the mandatory workspace header.

    `http_client` is injected by unit tests only (an `httpx2.Client` over a MockTransport).
    """
    key, workspace = _credentials(settings)
    return anthropic.Anthropic(
        api_key=key,
        default_headers={WORKSPACE_HEADER: workspace},
        max_retries=SDK_MAX_RETRIES,
        timeout=DEFAULT_TIMEOUT_S,
        http_client=http_client,
    )


_lock = threading.Lock()
_client: anthropic.Anthropic | None = None
_client_fingerprint: tuple[str, str] | None = None


def get_client() -> anthropic.Anthropic:
    """Process-cached `build_client(get_settings())`.

    The cache is keyed on the (key, workspace id) pair, so a settings swap (tests rebuild the
    settings singleton) can never reuse a client built from other credentials.
    """
    global _client, _client_fingerprint
    settings = _settings()
    fingerprint = _credentials(settings)
    with _lock:
        if _client is None or _client_fingerprint != fingerprint:
            _client = build_client(settings)
            _client_fingerprint = fingerprint
        return _client


def reset_client() -> None:
    """Drop the cached client (tests that override settings)."""
    global _client, _client_fingerprint
    with _lock:
        _client = None
        _client_fingerprint = None


def _json_output(response: Any, schema: dict[str, Any]) -> dict[str, Any] | None:
    """The schema-conforming JSON object in the response's text, or None (absent / invalid /
    truncated / refused)."""
    if getattr(response, "stop_reason", None) in ("max_tokens", "refusal"):
        return None
    text = "".join(
        getattr(block, "text", "") or ""
        for block in getattr(response, "content", None) or []
        if getattr(block, "type", None) == "text"
    ).strip()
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

def _usage_tokens(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    return int(getattr(usage, "input_tokens", 0) or 0), int(getattr(usage, "output_tokens", 0) or 0)


def _map_sdk_error(exc: anthropic.APIError) -> LLMError:
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError("timeout", "Anthropic request timed out")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError("connection", "Anthropic connection failed")
    if isinstance(exc, anthropic.APIStatusError):
        status = exc.status_code
        request_id = getattr(exc, "request_id", None) or exc.response.headers.get("request-id")
        return LLMError(f"http_{status}", f"Anthropic HTTP {status}", status=status, request_id=request_id)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return LLMError(f"http_{status}" if status else "connection", type(exc).__name__, status=status)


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
    """One structured-output `messages.create` (one re-ask at most).

    The request carries `output_config={"format": {"type": "json_schema", "schema":
    normalize_schema(input_schema)}}` and no tools / `tool_choice` (current models reject forced
    tool use). `tool_name` is kept for interface stability and names the output in errors and
    the re-ask; `content` is the response text parsed as JSON and checked against the ORIGINAL
    `input_schema` (see `_conform`).

    Raises `LLMUnavailable` (before any I/O) when network AI is off, `LLMError` on SDK errors
    (after the SDK's single retry) or when the re-ask still yields no valid JSON output.
    """
    if not is_available():
        raise LLMUnavailable("network AI unavailable (ANTHROPIC_API_KEY and ANTHROPIC_WORKSPACE_ID required)")
    client = get_client()
    output_config = {"format": {"type": "json_schema", "schema": normalize_schema(input_schema)}}
    prompts = (user, f"{user}\n\n{REASK_SUFFIX}")
    prompt_tokens = completion_tokens = 0
    started = time.monotonic()
    last_stop_reason: str | None = None
    for prompt in prompts:
        try:
            response = client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                output_config=output_config,
                timeout=timeout_s,
            )
        except anthropic.APIError as exc:
            raise _map_sdk_error(exc) from exc
        used_in, used_out = _usage_tokens(response)
        prompt_tokens += used_in
        completion_tokens += used_out
        last_stop_reason = getattr(response, "stop_reason", None)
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
    cause = "truncated" if last_stop_reason == "max_tokens" else "invalid_output"
    raise LLMError(cause, f"no valid {tool_name} JSON output after one re-ask")
