"""Anthropic adapter for `ModelClient`: structured JSON output through the Messages API.

The key comes only from CATALYST_ANTHROPIC_API_KEY, so coding sessions never bill to it.
No server-side fallback is requested: a refusal is reported, never re-run on another model
(AGENTS.md: a role never switches to a pricier model).
"""

import copy
import logging
import os
from collections.abc import Mapping
from typing import Any, cast

import anthropic
import httpx2
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

from catalyst.llm.client import (
    BatchRejectedError,
    Completion,
    ModelCallError,
    ModelError,
    ModelRefusalError,
    ModelTruncatedError,
)
from catalyst.llm.pricing import TokenUsage
from catalyst.llm.prompts import Prompt
from catalyst.settings import catalyst_anthropic_api_key

_log = logging.getLogger(__name__)
ANTHROPIC_API_URL = "https://api.anthropic.com"
TIMEOUT_SECONDS = 600.0


def api_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of `schema` in the form the JSON-schema output format accepts.

    The SDK's converter moves unsupported limits (lengths, patterns, numeric bounds) into
    descriptions. `ModelClient` still validates every answer against the full schema.
    """
    return anthropic.transform_schema(copy.deepcopy(schema))


def _usage(usage: anthropic.types.Usage) -> TokenUsage:
    return TokenUsage(
        input=usage.input_tokens,
        output=usage.output_tokens,
        cache_read=usage.cache_read_input_tokens or 0,
        cache_write=usage.cache_creation_input_tokens or 0,
    )


class AnthropicAdapter:
    """Calls Claude models; implements `catalyst.llm.client.ProviderAdapter`."""

    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        transport: httpx2.BaseTransport | None = None,
        max_retries: int = 2,
    ) -> None:
        """Create the adapter. `transport` is replaceable for tests.

        The API address is fixed, so the product key cannot follow an ANTHROPIC_BASE_URL set for
        some other tool; ANTHROPIC_CUSTOM_HEADERS would add headers to every request, so it is refused.
        """
        if os.environ.get("ANTHROPIC_CUSTOM_HEADERS"):
            raise RuntimeError("ANTHROPIC_CUSTOM_HEADERS is set; unset it before running product model calls")
        http_client = anthropic.DefaultHttpxClient(transport=transport) if transport else None
        self._client = anthropic.Anthropic(
            api_key=api_key,
            base_url=ANTHROPIC_API_URL,
            max_retries=max_retries,
            timeout=TIMEOUT_SECONDS,
            http_client=http_client,
        )

    def complete(
        self, *, model: str, prompt: Prompt, document: str, max_tokens: int, effort: str | None
    ) -> Completion:
        """Send the prompt's system text (cached) and the document; return the JSON answer text."""
        try:
            message = cast(
                anthropic.types.Message,
                self._client.messages.create(
                    **_params(model, prompt, document, max_tokens, effort)  # pyright: ignore[reportArgumentType]
                ),
            )
        except anthropic.APIStatusError as error:
            raise ModelCallError(f"Anthropic returned HTTP {error.status_code}: {error.message}") from error
        except anthropic.APIConnectionError as error:
            raise ModelCallError(f"could not reach Anthropic: {error}") from error
        return _completion(model, message)

    def submit_batch(
        self, *, model: str, prompt: Prompt, documents: Mapping[str, str], max_tokens: int, effort: str | None
    ) -> str:
        """Send one request per document through the Message Batches API (half price); return its id.

        Every request carries the same system block first, so it caches like a direct call.
        """
        requests = [
            Request(
                custom_id=name,
                params=MessageCreateParamsNonStreaming(
                    **_params(model, prompt, document, max_tokens, effort)  # pyright: ignore[reportArgumentType]
                ),
            )
            for name, document in documents.items()
        ]
        try:
            # Never retried: the SDK sends no idempotency key, so a retry after a lost reply could
            # create a second billed batch. The caller books the spend and decides (ADR 0087).
            return self._client.with_options(max_retries=0).messages.batches.create(requests=requests).id
        except anthropic.APIStatusError as error:
            message = f"Anthropic returned HTTP {error.status_code}: {error.message}"
            if 400 <= error.status_code < 500 and error.status_code != 408:
                raise BatchRejectedError(message) from error  # clearly refused: no batch exists
            raise ModelCallError(message) from error  # 408 or 5xx: a batch may exist
        except anthropic.APIConnectionError as error:  # includes timeouts
            raise ModelCallError(f"could not reach Anthropic: {error}") from error

    def batch_ended(self, batch_id: str) -> bool:
        """Whether the batch has finished processing (or finished cancelling)."""
        try:
            return self._client.messages.batches.retrieve(batch_id).processing_status == "ended"
        except anthropic.APIStatusError as error:
            raise ModelCallError(f"Anthropic returned HTTP {error.status_code}: {error.message}") from error
        except anthropic.APIError as error:
            raise ModelCallError(f"could not check the batch: {error}") from error

    def batch_results(self, batch_id: str) -> dict[str, Completion | ModelError | None]:
        """Each request's completion or billed failure; None where there is no answer to keep."""
        outcomes: dict[str, Completion | ModelError | None] = {}
        try:
            for entry in self._client.messages.batches.results(batch_id):
                result = entry.result
                if result.type != "succeeded":  # errored, expired or cancelled: not billed; retried next run
                    outcomes[entry.custom_id] = None
                    continue
                try:
                    outcomes[entry.custom_id] = _completion(result.message.model, result.message)
                except ModelError as error:
                    outcomes[entry.custom_id] = error
        except anthropic.APIStatusError as error:
            raise ModelCallError(f"Anthropic returned HTTP {error.status_code}: {error.message}") from error
        except (
            anthropic.APIError,
            ValueError,
        ) as error:  # a dropped download, or a line that is not a result
            raise ModelCallError(f"could not read the batch's results: {error}") from error
        return outcomes

    def cancel_batch(self, batch_id: str) -> None:
        """Cancel what has not finished; requests already processed stay billed and collectable."""
        try:
            self._client.messages.batches.cancel(batch_id)
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
            _log.warning("could not cancel batch %s: %s", batch_id, error)


def _params(model: str, prompt: Prompt, document: str, max_tokens: int, effort: str | None) -> dict[str, Any]:
    """Return the request, the same for a direct call and a batched one: fixed instructions first."""
    output_config: dict[str, Any] = {
        "format": {"type": "json_schema", "schema": api_schema(prompt.output_schema)}
    }
    if effort:
        output_config["effort"] = effort
    return {
        "model": model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": prompt.system, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": document}],
        "output_config": output_config,
    }


def _completion(model: str, message: anthropic.types.Message) -> Completion:
    """Turn a response into a `Completion`, or raise the matching `ModelError` carrying its usage."""
    usage = _usage(message.usage)
    if message.stop_reason == "refusal":
        raise ModelRefusalError(f"{model} declined the request", usage=usage)
    if message.stop_reason in ("max_tokens", "model_context_window_exceeded"):
        raise ModelTruncatedError(f"{model} stopped early: {message.stop_reason}", usage=usage)
    if message.stop_reason != "end_turn":
        raise ModelCallError(f"{model} stopped for an unexpected reason: {message.stop_reason}", usage=usage)
    text = "".join(block.text for block in message.content if block.type == "text")
    return Completion(
        text=text,
        model=message.model,
        request_id=getattr(message, "_request_id", None),  # a batched answer has no request of its own
        stop_reason=message.stop_reason or "",
        usage=usage,
    )


def from_settings() -> AnthropicAdapter:
    """Build the adapter with the product's own key from the environment."""
    return AnthropicAdapter(api_key=catalyst_anthropic_api_key())
