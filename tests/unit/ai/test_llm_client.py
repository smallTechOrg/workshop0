"""router0 provider + provider selection, no network (spec/agent.md §Testing — router0).

Every router0 request goes through an in-process `httpx.MockTransport` that replays canned
OpenAI-style chat completions. Credentials are FAKE values set on the live settings instance,
so a failing assertion can never print a real `.env` key.
"""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from src.workshop0.ai import anthropic_client, llm_client
from src.workshop0.ai.llm_client import LLMError, LLMResult, LLMUnavailable
from src.workshop0.config.settings import Settings, get_settings

FAKE_KEY = "r0-sk-unit-fake-key-0001"
FAKE_BASE = "https://router0.unit.test"
TOOL = "submit_pair"
SCHEMA = {
    "type": "object",
    "properties": {"word": {"type": "string"}, "number": {"type": "integer"}},
    "required": ["word", "number"],
}
MODEL = "claude-haiku-5-5"


def _completion(content: str | None, *, finish: str = "stop", tokens: tuple[int, int] = (11, 7)) -> dict:
    return {
        "id": "chatcmpl-unit",
        "object": "chat.completion",
        "model": MODEL,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}],
        "usage": {"prompt_tokens": tokens[0], "completion_tokens": tokens[1], "total_tokens": sum(tokens)},
    }


GOOD = _completion(json.dumps({"word": "hello", "number": 3}))
PROSE = _completion("Sure, here you go: word=hi")


class Recorder:
    """A MockTransport handler that replays canned (status, body) replies in order."""

    def __init__(self, *replies: tuple[int, dict]) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.replies[min(len(self.requests), len(self.replies)) - 1]
        return httpx.Response(status, json=body, headers={"X-Router0-Request-Id": f"r0-unit-{len(self.requests)}"})

    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def router0(monkeypatch):
    """Fake router0 credentials (and no Anthropic ones), no backoff sleeps."""
    settings = get_settings()
    monkeypatch.setattr(settings, "router0_api_key", FAKE_KEY)
    monkeypatch.setattr(settings, "router0_base_url", FAKE_BASE + "/")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(settings, "anthropic_workspace_id", "")
    monkeypatch.setattr(llm_client.time, "sleep", lambda _s: None)
    llm_client.reset_client()
    yield settings
    llm_client.reset_client()


@pytest.fixture
def mock_router0(monkeypatch, router0):
    def _install(recorder: Recorder) -> Recorder:
        client = llm_client.build_client(get_settings(), transport=httpx.MockTransport(recorder))
        monkeypatch.setattr(llm_client, "get_client", lambda: client)
        return recorder

    return _install


def _call(**overrides) -> LLMResult:
    kwargs = {
        "system": "You extract a word and a number.",
        "user": "The word is hello and the number is 3.",
        "tool_name": TOOL,
        "input_schema": SCHEMA,
        "model": MODEL,
        "max_tokens": 64,
        "timeout_s": 5,
    }
    kwargs.update(overrides)
    return llm_client.call_json(**kwargs)


# ------------------------------------------------------------------ happy path


def test_call_json_posts_an_openai_chat_completion_to_router0(mock_router0):
    recorder = mock_router0(Recorder((200, GOOD)))

    result = _call()

    assert result.content == {"word": "hello", "number": 3}
    assert (result.prompt_tokens, result.completion_tokens) == (11, 7)
    assert result.model == MODEL
    assert result.cost_usd == Decimal("0.000046")  # 11 * 1.00/M + 7 * 5.00/M (pricing table)
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert str(request.url) == FAKE_BASE + "/v1/chat/completions"  # trailing slash trimmed
    assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    assert "anthropic-workspace-id" not in request.headers
    body = recorder.bodies()[0]
    assert body["model"] == MODEL and body["max_tokens"] == 64
    # prompt-based JSON: no provider-specific structured-output or tool fields
    for key in ("response_format", "tools", "tool_choice", "output_config"):
        assert key not in body
    system, user = body["messages"]
    assert system["role"] == "system" and user["role"] == "user"
    # text-only content (router0 rejects image parts)
    assert isinstance(system["content"], str) and isinstance(user["content"], str)
    assert system["content"].startswith("You extract a word and a number.")
    assert llm_client.SCHEMA_INSTRUCTIONS in system["content"]
    shown = json.loads(system["content"].rsplit("\n", 1)[1])
    assert shown == {**SCHEMA, "additionalProperties": False}
    assert user["content"] == "The word is hello and the number is 3."


def test_reply_in_a_code_fence_is_accepted(mock_router0):
    mock_router0(Recorder((200, _completion('```json\n{"word": "hi", "number": 2}\n```'))))

    assert _call().content == {"word": "hi", "number": 2}


def test_does_not_mutate_the_callers_schema(mock_router0):
    mock_router0(Recorder((200, GOOD)))
    schema = json.loads(json.dumps({**SCHEMA, "properties": {**SCHEMA["properties"], "number": {"type": "integer", "minimum": 0}}}))
    snapshot = json.loads(json.dumps(schema))

    _call(input_schema=schema)

    assert schema == snapshot


# ------------------------------------------------------------------ re-ask


def test_reask_on_prose_sums_tokens_and_cost(mock_router0):
    recorder = mock_router0(Recorder((200, PROSE), (200, _completion(json.dumps({"word": "hi", "number": 1}), tokens=(20, 9)))))

    result = _call()

    assert result.content == {"word": "hi", "number": 1}
    first, second = recorder.bodies()
    assert second["messages"][1]["content"].endswith(llm_client.REASK_SUFFIX)
    assert second["messages"][0] == first["messages"][0]
    assert (result.prompt_tokens, result.completion_tokens) == (31, 16)
    assert result.cost_usd == Decimal("0.000111")


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(_completion(json.dumps({"word": "hello"})), id="missing-required"),
        pytest.param(_completion(json.dumps({"word": "hello", "number": "3"})), id="wrong-type"),
        pytest.param(_completion(json.dumps({"word": "hi", "number": 3, "extra": 1})), id="extra-key"),
        pytest.param(_completion(json.dumps(["hello", 3])), id="top-level-array"),
        pytest.param(_completion(None), id="null-content"),
        pytest.param(_completion("   "), id="blank"),
        pytest.param({"choices": []}, id="no-choices"),
        pytest.param(_completion(json.dumps({"word": "x", "number": 1}), finish="content_filter"), id="filtered"),
    ],
)
def test_invalid_output_triggers_exactly_one_reask(mock_router0, bad):
    recorder = mock_router0(Recorder((200, bad), (200, GOOD)))

    assert _call().content == {"word": "hello", "number": 3}
    assert len(recorder.requests) == 2


def test_two_invalid_replies_raise_invalid_output(mock_router0):
    recorder = mock_router0(Recorder((200, PROSE), (200, PROSE)))

    with pytest.raises(LLMError) as excinfo:
        _call()

    assert excinfo.value.cause == "invalid_output"
    assert len(recorder.requests) == 2


def test_length_finish_twice_raises_truncated(mock_router0):
    cut = _completion('{"word": "hel', finish="length")
    mock_router0(Recorder((200, cut), (200, cut)))

    with pytest.raises(LLMError) as excinfo:
        _call()

    assert excinfo.value.cause == "truncated"


def test_stripped_bounds_still_enforced_in_python(mock_router0):
    schema = {
        "type": "object",
        "properties": {
            "number": {"type": "integer", "minimum": 1, "maximum": 5},
            "tags": {"type": "array", "maxItems": 2, "items": {"type": "string"}},
        },
        "required": ["number", "tags"],
    }
    mock_router0(
        Recorder(
            (200, _completion(json.dumps({"number": 9, "tags": []}))),
            (200, _completion(json.dumps({"number": 4, "tags": ["a", "b", "c"]}))),
        )
    )

    assert _call(input_schema=schema).content == {"number": 4, "tags": ["a", "b"]}


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize("status", [400, 401, 402, 404, 429])
def test_4xx_maps_to_http_status_without_retry(mock_router0, status):
    error = {"error": {"type": "invalid_request_error", "code": "x", "message": "bad"}}
    recorder = mock_router0(Recorder((status, error)))

    with pytest.raises(LLMError) as excinfo:
        _call()

    assert excinfo.value.cause == f"http_{status}"
    assert excinfo.value.status == status
    assert excinfo.value.request_id == "r0-unit-1"
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_is_retried_once_then_mapped(mock_router0, status):
    recorder = mock_router0(Recorder((status, {"error": {"message": "upstream"}})))

    with pytest.raises(LLMError) as excinfo:
        _call()

    assert excinfo.value.cause == f"http_{status}"
    assert excinfo.value.request_id == "r0-unit-2"
    assert len(recorder.requests) == 2


def test_5xx_then_success_returns_result(mock_router0):
    recorder = mock_router0(Recorder((503, {"error": {"message": "busy"}}), (200, GOOD)))

    assert _call().content == {"word": "hello", "number": 3}
    assert len(recorder.requests) == 2


@pytest.mark.parametrize(
    ("exc", "cause"),
    [(httpx.ReadTimeout, "timeout"), (httpx.ConnectError, "connection")],
)
def test_transport_errors_are_retried_once_then_mapped(mock_router0, exc, cause):
    class Failing(Recorder):
        def __call__(self, request):
            self.requests.append(request)
            raise exc("boom", request=request)

    recorder = mock_router0(Failing())

    with pytest.raises(LLMError) as excinfo:
        _call()

    assert excinfo.value.cause == cause and excinfo.value.status is None
    assert len(recorder.requests) == 2


def test_error_never_contains_the_key(mock_router0):
    mock_router0(Recorder((401, {"error": {"message": f"bad token {FAKE_KEY}"}})))

    with pytest.raises(LLMError) as excinfo:
        _call()

    assert FAKE_KEY not in f"{excinfo.value!s} {excinfo.value!r} {excinfo.value.cause}"


# ------------------------------------------------------------------ provider selection


def test_router0_wins_when_both_providers_are_configured(mock_router0, monkeypatch):
    recorder = mock_router0(Recorder((200, GOOD)))
    monkeypatch.setattr(get_settings(), "anthropic_api_key", "sk-ant-unit")
    monkeypatch.setattr(get_settings(), "anthropic_workspace_id", "wrkspc_unit")
    monkeypatch.setattr(anthropic_client, "call_json", lambda **_: pytest.fail("Anthropic must not be called"))

    assert llm_client.provider() == "router0"
    assert _call().content == {"word": "hello", "number": 3}
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("blank", ["router0_api_key", "router0_base_url"])
def test_half_configured_router0_falls_back_to_anthropic(router0, monkeypatch, blank):
    monkeypatch.setattr(router0, blank, "  ")
    monkeypatch.setattr(router0, "anthropic_api_key", "sk-ant-unit")
    monkeypatch.setattr(router0, "anthropic_workspace_id", "wrkspc_unit")
    monkeypatch.setattr(llm_client, "get_client", lambda: pytest.fail("router0 must not be called"))
    calls: list[dict] = []
    sentinel = LLMResult({"word": "a", "number": 1}, 1, 1, Decimal("0"), 1, MODEL)
    monkeypatch.setattr(anthropic_client, "call_json", lambda **kw: calls.append(kw) or sentinel)

    assert llm_client.provider() == "anthropic"
    assert _call() is sentinel
    assert calls[0]["model"] == MODEL and calls[0]["tool_name"] == TOOL


def test_nothing_configured_is_unavailable_with_zero_requests(mock_router0, monkeypatch):
    recorder = mock_router0(Recorder((200, GOOD)))
    monkeypatch.setattr(get_settings(), "router0_api_key", "")

    assert llm_client.provider() is None
    assert llm_client.is_available() is False
    with pytest.raises(LLMUnavailable):
        _call()
    assert recorder.requests == []


def test_router0_call_json_refuses_without_router0_config(router0, monkeypatch):
    monkeypatch.setattr(router0, "router0_base_url", "")
    with pytest.raises(LLMUnavailable):
        llm_client.router0_call_json(
            system="s", user="u", tool_name=TOOL, input_schema=SCHEMA, model=MODEL, max_tokens=8, timeout_s=1
        )


def test_get_client_is_cached_and_rebuilt_when_credentials_change(router0, monkeypatch):
    first = llm_client.get_client()
    assert llm_client.get_client() is first
    monkeypatch.setattr(router0, "router0_api_key", "r0-sk-unit-other")
    second = llm_client.get_client()
    assert second is not first
    llm_client.reset_client()
    assert llm_client.get_client() is not second


def test_router0_settings_default_off():
    fields = Settings.model_fields
    assert fields["router0_base_url"].default == ""
    assert fields["router0_api_key"].default == ""
