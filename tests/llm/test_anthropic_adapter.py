"""The Anthropic adapter against the provider contract, with API-shaped responses.

Response bodies follow the Messages API documentation. A recorded live response replaces them
once the owner has created CATALYST_ANTHROPIC_API_KEY (docs/setup.md Part 2).
"""

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from catalyst.llm.anthropic_adapter import AnthropicAdapter, api_schema
from catalyst.llm.client import BatchRejectedError, ModelError, ProviderAdapter
from llm.provider_contract import PROMPT, ProviderContract

USAGE = {
    "input_tokens": 412,
    "output_tokens": 31,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 290,
}


def _message(
    content: list[dict[str, Any]], stop_reason: str, model: str = "claude-sonnet-5-5"
) -> dict[str, Any]:
    return {
        "id": "msg_01",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": USAGE,
    }


class TestAnthropicContract(ProviderContract):
    """Run the shared contract against the Anthropic adapter."""

    def adapter(self, replies: list[tuple[int, dict[str, Any]]]) -> ProviderAdapter:
        self._sent: list[dict[str, Any]] = []
        self._headers: list[httpx2.Headers] = []
        queue = list(replies)

        def handler(request: httpx2.Request) -> httpx2.Response:
            self._sent.append(json.loads(request.content))
            self._headers.append(request.headers)
            status, body = queue.pop(0)
            # retry-after-ms keeps the SDK's retry backoff out of test time.
            return httpx2.Response(
                status, json=body, headers={"request-id": "req_test_1", "retry-after-ms": "1"}
            )

        return AnthropicAdapter(
            api_key="test-key",
            transport=httpx2.MockTransport(handler),
            max_retries=2,
        )

    def success_body(self, text: str, model: str) -> dict[str, Any]:
        return _message([{"type": "text", "text": text}], "end_turn", model)

    def thinking_then_text_body(self, text: str, model: str) -> dict[str, Any]:
        thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
        return _message([thinking, {"type": "text", "text": text}], "end_turn", model)

    def refusal_body(self) -> dict[str, Any]:
        body = _message([], "refusal")
        body["stop_details"] = {"type": "refusal", "category": None, "explanation": "declined"}
        return body

    def truncated_body(self) -> dict[str, Any]:
        return _message([{"type": "text", "text": '{"mentions_pdufa": tr'}], "max_tokens")

    def sent_requests(self) -> list[dict[str, Any]]:
        return self._sent

    def test_the_api_key_comes_from_the_constructor_only(self) -> None:
        self.adapter([(200, self.success_body("{}", self.model))]).complete(
            model=self.model, prompt=PROMPT, document="d", max_tokens=10, effort=None
        )
        # anthropic 2.x sends an API key as a bearer token, no longer as `x-api-key`.
        assert self._headers[0]["authorization"] == "Bearer test-key"
        assert "x-api-key" not in self._headers[0]

    def test_the_output_schema_and_cached_system_prompt_are_sent(self) -> None:
        self.adapter([(200, self.success_body("{}", self.model))]).complete(
            model=self.model, prompt=PROMPT, document="d", max_tokens=10, effort="low"
        )
        sent = self._sent[0]
        schema = sent["output_config"]["format"]["schema"]
        assert sent["output_config"]["format"]["type"] == "json_schema"
        assert schema["required"] == ["mentions_pdufa", "quote"]
        assert schema["additionalProperties"] is False
        assert schema["properties"]["mentions_pdufa"] == {"type": "boolean"}
        assert schema["properties"]["quote"]["type"] == "string"
        assert "minLength" not in schema["properties"]["quote"]
        assert sent["output_config"]["effort"] == "low"
        assert sent["system"][0]["text"] == PROMPT.system
        assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_api_schema_moves_unsupported_limits_out_of_the_schema() -> None:
    schema = api_schema(PROMPT.output_schema)
    quote = schema["properties"]["quote"]
    assert quote["type"] == "string"
    assert "minLength" not in quote
    assert "maxLength" not in quote
    assert schema["additionalProperties"] is False
    assert PROMPT.output_schema["properties"]["quote"]["minLength"] == 1  # original untouched


def test_api_schema_keeps_properties_named_like_keywords() -> None:
    schema = api_schema(
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["minimum", "pattern"],
            "properties": {"minimum": {"type": "integer"}, "pattern": {"type": "string"}},
        }
    )
    assert set(schema["properties"]) == {"minimum", "pattern"}


def test_the_key_goes_only_to_anthropic_whatever_the_environment_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "someone-elses-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "someone-elses-key")
    monkeypatch.setenv("ANTHROPIC_PROFILE", "someone-elses-profile")
    monkeypatch.setenv("ANTHROPIC_IDENTITY_TOKEN", "someone-elses-identity-token")
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_message([{"type": "text", "text": "{}"}], "end_turn"))

    adapter = AnthropicAdapter(api_key="product-key", transport=httpx2.MockTransport(handler))
    adapter.complete(model="claude-sonnet-5-5", prompt=PROMPT, document="d", max_tokens=10, effort=None)
    assert seen[0].url.host == "api.anthropic.com"
    # anthropic 2.x sends an API key as a bearer token; the product key is the only credential sent.
    assert seen[0].headers["authorization"] == "Bearer product-key"
    assert "x-api-key" not in seen[0].headers
    sent = " ".join(seen[0].headers.values())
    assert "someone-elses" not in sent


def test_custom_headers_from_the_environment_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Forward-To: gateway.example")
    with pytest.raises(RuntimeError, match="ANTHROPIC_CUSTOM_HEADERS"):
        AnthropicAdapter(api_key="product-key")


@pytest.mark.parametrize("stop_reason", ["model_context_window_exceeded", "pause_turn", "stop_sequence"])
def test_any_unexpected_stop_reason_is_an_error_not_an_answer(stop_reason: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_message([{"type": "text", "text": '{"a": 1}'}], stop_reason))

    adapter = AnthropicAdapter(api_key="k", transport=httpx2.MockTransport(handler))
    with pytest.raises(ModelError, match=stop_reason):
        adapter.complete(model="claude-sonnet-5-5", prompt=PROMPT, document="d", max_tokens=10, effort=None)


def test_a_missing_api_key_is_a_setup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from catalyst.llm.anthropic_adapter import from_settings
    from catalyst.settings import MissingSettingError

    monkeypatch.delenv("CATALYST_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-be-used")
    with pytest.raises(MissingSettingError, match="CATALYST_ANTHROPIC_API_KEY"):
        from_settings()


class TestBatches:
    """The Message Batches calls, against API-shaped responses (ADR 0087)."""

    def _adapter(self, routes: dict[str, tuple[int, Any]]) -> tuple[AnthropicAdapter, list[httpx2.Request]]:
        seen: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            status, body = routes[f"{request.method} {request.url.path}"]
            if isinstance(body, str):  # results come back as JSON lines
                return httpx2.Response(status, content=body.encode(), headers={"retry-after-ms": "1"})
            return httpx2.Response(status, json=body, headers={"retry-after-ms": "1"})

        return AnthropicAdapter(api_key="k", transport=httpx2.MockTransport(handler)), seen

    def test_each_request_carries_the_same_cached_system_block_first_and_the_schema(self) -> None:
        batch = {"id": "msgbatch_1", "type": "message_batch", "processing_status": "in_progress"}
        adapter, seen = self._adapter({"POST /v1/messages/batches": (200, batch)})
        adapter_id = adapter.submit_batch(
            model="claude-sonnet-5-5", prompt=PROMPT, documents={"r0": "one", "r1": "two"}, max_tokens=50,
            effort="medium",
        )  # fmt: skip
        assert adapter_id == "msgbatch_1"
        requests = json.loads(seen[0].content)["requests"]
        assert [r["custom_id"] for r in requests] == ["r0", "r1"]
        systems = [r["params"]["system"] for r in requests]
        assert (
            systems[0]
            == systems[1]
            == [{"type": "text", "text": PROMPT.system, "cache_control": {"type": "ephemeral"}}]
        )
        assert [r["params"]["messages"][0]["content"] for r in requests] == ["one", "two"]
        assert requests[0]["params"]["output_config"]["effort"] == "medium"
        assert requests[0]["params"]["output_config"]["format"]["type"] == "json_schema"

    def test_results_map_by_custom_id_and_only_a_success_has_an_answer(self) -> None:
        ok = {"custom_id": "r1", "result": {"type": "succeeded", "message": _message(
            [{"type": "text", "text": "{}"}], "end_turn")}}  # fmt: skip
        refused = _message([], "refusal")
        refused["stop_details"] = {"type": "refusal", "category": None, "explanation": "declined"}
        lines = [
            {"custom_id": "r0", "result": {"type": "expired"}},
            ok,
            {"custom_id": "r2", "result": {"type": "succeeded", "message": refused}},
            {"custom_id": "r3", "result": {"type": "errored", "error": {"type": "error",
                "error": {"type": "api_error", "message": "x"}}}},
        ]  # fmt: skip
        done = {"id": "msgbatch_1", "type": "message_batch", "processing_status": "ended"}
        done["results_url"] = "https://api.anthropic.com/v1/messages/batches/msgbatch_1/results"
        adapter, _ = self._adapter(
            {
                "GET /v1/messages/batches/msgbatch_1": (200, done),
                "GET /v1/messages/batches/msgbatch_1/results": (200, "\n".join(json.dumps(x) for x in lines)),
            }
        )
        outcomes = adapter.batch_results("msgbatch_1")
        assert outcomes["r0"] is None
        assert outcomes["r3"] is None
        ok_outcome = outcomes["r1"]
        assert not isinstance(ok_outcome, ModelError)
        assert ok_outcome is not None
        assert ok_outcome.usage.cache_write == 290
        assert isinstance(outcomes["r2"], ModelError)
        assert outcomes["r2"].usage.input == 412  # a refusal is billed, so its tokens are kept

    def test_ended_follows_the_processing_status(self) -> None:
        for status, ended in (("in_progress", False), ("canceling", False), ("ended", True)):
            adapter, _ = self._adapter({
                "GET /v1/messages/batches/b": (
                    200,
                    {"id": "b", "type": "message_batch", "processing_status": status},
                )
            })  # fmt: skip
            assert adapter.batch_ended("b") is ended


class TestBatchFailures:
    """A failing status check, download or result is a `ModelCallError`, never a raw SDK error (ADR 0087)."""

    def _adapter(self, status: int, body: Any) -> AnthropicAdapter:
        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(status, json=body, headers={"retry-after-ms": "1"})

        return AnthropicAdapter(api_key="k", transport=httpx2.MockTransport(handler), max_retries=0)

    def test_a_failed_status_check_is_a_model_call_error(self) -> None:
        with pytest.raises(ModelError):
            self._adapter(500, {"type": "error", "error": {"type": "api_error", "message": "x"}}).batch_ended(
                "b"
            )

    def test_a_failed_results_download_is_a_model_call_error(self) -> None:
        with pytest.raises(ModelError):
            self._adapter(
                500, {"type": "error", "error": {"type": "api_error", "message": "x"}}
            ).batch_results("b")

    def test_a_result_line_that_cannot_be_read_is_a_model_call_error(self) -> None:
        done = {"id": "b", "type": "message_batch", "processing_status": "ended"}
        done["results_url"] = "https://api.anthropic.com/v1/messages/batches/b/results"

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/results"):
                return httpx2.Response(200, content=b"{not json}\n")
            return httpx2.Response(200, json=done)

        adapter = AnthropicAdapter(api_key="k", transport=httpx2.MockTransport(handler), max_retries=0)
        with pytest.raises(ModelError):
            adapter.batch_results("b")


class TestSubmitIsNeverRetried:
    """A batch may have been created even if the reply was lost, so submit sends exactly once (ADR 0087)."""

    def _submit(
        self, handler: Callable[[httpx2.Request], httpx2.Response]
    ) -> tuple[list[httpx2.Request], Exception | None]:
        seen: list[httpx2.Request] = []

        def counting(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return handler(request)

        adapter = AnthropicAdapter(api_key="k", transport=httpx2.MockTransport(counting))  # default retries
        try:
            adapter.submit_batch(
                model="claude-sonnet-5-5", prompt=PROMPT, documents={"r0": "d"}, max_tokens=5, effort=None
            )
        except Exception as error:
            return seen, error
        return seen, None

    @staticmethod
    def _error(status: int) -> Callable[[httpx2.Request], httpx2.Response]:
        body = {"type": "error", "error": {"type": "api_error", "message": "x"}}

        def reply(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(status, json=body, headers={"retry-after-ms": "1"})

        return reply

    def test_a_server_error_is_sent_once_and_is_uncertain(self) -> None:
        seen, error = self._submit(self._error(500))
        assert len(seen) == 1
        assert isinstance(error, ModelError)
        assert not isinstance(error, BatchRejectedError)

    def test_a_dropped_connection_is_sent_once_and_is_uncertain(self) -> None:
        def drop(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("reset", request=request)

        seen, error = self._submit(drop)
        assert len(seen) == 1
        assert isinstance(error, ModelError)
        assert not isinstance(error, BatchRejectedError)

    def test_a_timeout_is_sent_once_and_is_uncertain(self) -> None:
        def slow(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ReadTimeout("slow", request=request)

        seen, error = self._submit(slow)
        assert len(seen) == 1
        assert isinstance(error, ModelError)
        assert not isinstance(error, BatchRejectedError)

    def test_a_408_is_uncertain(self) -> None:
        seen, error = self._submit(self._error(408))
        assert len(seen) == 1
        assert isinstance(error, ModelError)
        assert not isinstance(error, BatchRejectedError)

    @pytest.mark.parametrize("status", [400, 401, 403, 413, 429])
    def test_a_4xx_other_than_408_is_a_clear_rejection(self, status: int) -> None:
        seen, error = self._submit(self._error(status))
        assert len(seen) == 1
        assert isinstance(error, BatchRejectedError)
