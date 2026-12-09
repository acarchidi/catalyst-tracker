"""`ModelClient`: the only way any agent calls a model (AGENTS.md: Model calls).

One call: check the role's daily spend cap, call the role's configured model through its
provider adapter, record the call and its cost, then return the output only if it validates
against the prompt's JSON Schema. The client never retries on another model.
"""

import hashlib
import json
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from jsonschema import Draft202012Validator

from catalyst.llm.config import ModelConfig
from catalyst.llm.ledger import SpendLedger, new_york_day
from catalyst.llm.pricing import BATCH_PRICE_FACTOR, TokenUsage, cost_usd
from catalyst.llm.prompts import Prompt
from catalyst.logs import log_alert, log_event
from catalyst.schemas import ModelCall, ModelCallStatus

CHARS_PER_TOKEN_ESTIMATE = 3  # deliberately low, so the worst-case estimate is high
# For a role's input limit: an ordinary estimate for English text, so the limit means what it says.
# The cap check above stays on its own, more cautious estimate (ADR 0038).
CHARS_PER_INPUT_TOKEN = 4

BATCH_POLL_SECONDS = 20.0
BATCH_MAX_WAIT_SECONDS = 15 * 60.0  # one stage waits no longer than this for its batch
BATCH_MARGIN_SECONDS = 3 * 60.0  # kept back from a stage's time for cancelling and storing answers
CANCEL_GRACE_SECONDS = 120.0  # how long to wait for a cancelled batch to settle, so what finished is kept

_PENDING = "{role}: no batch answer this run; the next run tries again"

_log = logging.getLogger(__name__)


class ModelError(Exception):
    """Base class for model-call failures. `usage` is what the provider billed, if known."""

    def __init__(self, message: str, usage: TokenUsage | None = None) -> None:
        """Keep the billed usage so the failed call can still be costed."""
        super().__init__(message)
        self.usage = usage or TokenUsage()


class ModelCallError(ModelError):
    """The provider returned an error or could not be reached."""


class ModelRefusalError(ModelError):
    """The model declined the request. The claim goes to the review queue; no other model is tried."""


class ModelTruncatedError(ModelError):
    """The answer hit the token limit before it was complete."""


class ModelOutputInvalidError(ModelError):
    """The answer was not JSON, or did not match the prompt's output schema."""


class ModelSwitchedError(ModelError):
    """The provider answered with a different model than the one configured."""


class InputTooLargeError(ModelError):
    """The document is over the role's input limit, so it was never sent and nothing was billed."""

    def __init__(self, role: str, estimated_tokens: int, limit: int) -> None:
        """Keep the estimate and the limit, for the job's log."""
        super().__init__(f"{role}: the document is about {estimated_tokens} tokens; the limit is {limit}")
        self.estimated_tokens = estimated_tokens
        self.limit = limit


def batch_wait_seconds(seconds_left: float | None) -> float:
    """How long a stage may wait for its batch: what is left of its time, less a margin, up to a limit."""
    if seconds_left is None:
        return BATCH_MAX_WAIT_SECONDS
    return max(0.0, min(BATCH_MAX_WAIT_SECONDS, seconds_left - BATCH_MARGIN_SECONDS))


class BatchRejectedError(ModelCallError):
    """Anthropic clearly refused to create a batch (a 4xx other than 408), so none exists."""


class BatchPendingError(ModelError):
    """A batched request got no answer this run (not finished, errored, expired, or cancelled).

    Nothing was billed for it; the document is left for the next run (ADR 0087).
    """


class SpendCapReachedError(Exception):
    """The role has reached its daily spend cap. It stops; it never moves to another model."""


@dataclass(frozen=True)
class Completion:
    """What a provider adapter returns: raw text plus billing facts."""

    text: str
    model: str
    request_id: str | None
    stop_reason: str
    usage: TokenUsage


class ProviderAdapter(Protocol):
    """One model provider. Adding a provider means one adapter that passes the contract tests."""

    name: str

    def complete(
        self, *, model: str, prompt: Prompt, document: str, max_tokens: int, effort: str | None
    ) -> Completion:
        """Send one prompt and document; return the answer text, or raise a `ModelError`."""
        ...


class BatchAdapter(Protocol):
    """An adapter that can also send many requests of one prompt as a discounted batch (ADR 0087)."""

    def submit_batch(
        self, *, model: str, prompt: Prompt, documents: Mapping[str, str], max_tokens: int, effort: str | None
    ) -> str:
        """Send one request per `custom_id: document`; return the batch id."""
        ...

    def batch_ended(self, batch_id: str) -> bool:
        """Whether the batch has finished (including after a cancel)."""
        ...

    def batch_results(self, batch_id: str) -> dict[str, Completion | ModelError | None]:
        """Per request: its completion, its billed failure, or None (errored, expired, cancelled)."""
        ...

    def cancel_batch(self, batch_id: str) -> None:
        """Ask for the rest of the batch to be cancelled."""
        ...


@dataclass
class BatchSummary:
    """What one `prefetch` did, for the job's log."""

    submitted: int = 0
    answered: int = 0
    pending: int = 0  # no answer this run; left for the next one
    over_cap: int = 0  # not sent, because the role's cap could not cover them
    timed_out: bool = False


@dataclass(frozen=True)
class ModelResult:
    """A validated answer and everything needed to trace it (spec: Traceability)."""

    data: dict[str, Any]
    provider: str
    model: str
    prompt_id: str
    prompt_version: str
    usage: TokenUsage
    cost_usd: Decimal
    latency_ms: int
    request_id: str | None
    call_id: UUID


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ModelClient:
    """Calls models for agent roles under the rules in config/models.toml."""

    def __init__(
        self,
        config: ModelConfig,
        adapters: Mapping[str, ProviderAdapter],
        ledger: SpendLedger,
        now: Callable[[], datetime] = _utc_now,
        *,
        batch: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a client; `now`, `sleep` and `monotonic` are replaceable for tests.

        With `batch`, `prefetch` sends work that can wait through the discounted batch API (ADR 0087).
        """
        self._config = config
        self._adapters = adapters
        self._ledger = ledger
        self._now = now
        self._batch = batch
        self._sleep = sleep
        self._monotonic = monotonic
        # Answers (or the reason for none) that a batch brought back, handed out by `run`.
        self._answers: dict[tuple[str, str, str, str], ModelResult | Exception] = {}

    def run(self, role: str, prompt: Prompt, document: str) -> ModelResult:
        """Run `prompt` on `document` as `role` and return the validated answer."""
        settings = self._config.roles[role]
        limit = self._config.max_input_tokens(role)
        estimated = math.ceil(len(document) / CHARS_PER_INPUT_TOKEN)
        if limit is not None and estimated > limit:
            raise InputTooLargeError(role, estimated, limit)
        answer = self._answers.pop(_answer_key(role, prompt, document), None)
        if isinstance(answer, ModelResult):
            return answer  # already recorded, at the batch price, when the batch's results arrived
        if answer is not None:
            raise answer
        started_at = self._now()
        worst_case = self._check_cap(role, prompt, document, started_at)
        adapter = self._adapters[settings.provider]
        started = time.monotonic()

        def record(
            model: str, usage: TokenUsage, request_id: str | None, status: ModelCallStatus
        ) -> ModelCall:
            return self._record(
                role, settings.provider, model, prompt, usage, started, started_at, request_id, status
            )

        try:
            completion = adapter.complete(
                model=settings.model,
                prompt=prompt,
                document=document,
                max_tokens=settings.max_tokens,
                effort=settings.effort,
            )
        except ModelError as error:
            record(settings.model, error.usage, None, _status(error))
            raise
        except BaseException:
            # The request may have been billed; record the worst case so the cap still counts it.
            self._record(role, settings.provider, settings.model, prompt, TokenUsage(), started, started_at,
                         None, ModelCallStatus.ERROR, cost=worst_case)  # fmt: skip
            raise
        if completion.model != settings.model:
            record(completion.model, completion.usage, completion.request_id, ModelCallStatus.MODEL_SWITCHED)
            raise ModelSwitchedError(f"{role}: asked for {settings.model}, got {completion.model}")
        try:
            data = _validated(completion.text, prompt)
        except ModelOutputInvalidError:
            record(completion.model, completion.usage, completion.request_id, ModelCallStatus.INVALID_OUTPUT)
            raise
        call = record(completion.model, completion.usage, completion.request_id, ModelCallStatus.OK)
        return ModelResult(
            data=data,
            provider=settings.provider,
            model=completion.model,
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            usage=completion.usage,
            cost_usd=call.cost_usd,
            latency_ms=call.latency_ms,
            request_id=completion.request_id,
            call_id=call.id,
        )

    @property
    def batching(self) -> bool:
        """Whether `prefetch` sends work through the batch API."""
        return self._batch

    def prefetch(
        self, role: str, prompt: Prompt, documents: Sequence[str], *, wait_seconds: float
    ) -> BatchSummary:
        """Answer `documents` for `role` as one batch at half price, for `run` to hand out later.

        Each request's worst case (at the batch price) must fit under the role's remaining daily cap
        or it is not sent. The batch is polled for at most `wait_seconds`; then the rest is
        cancelled and left for the next run. Each answer is costed and recorded when it arrives.
        Afterwards `run` on any of these documents returns the answer, or raises the reason it has
        none; it never makes a full-price call for them. Without `batch`, this does nothing.
        """
        summary = BatchSummary()
        settings = self._config.roles[role]
        adapter = self._adapters[settings.provider]
        if not self._batch or not hasattr(adapter, "submit_batch"):
            return summary
        batcher: BatchAdapter = adapter  # pyright: ignore[reportAssignmentType]
        limit = self._config.max_input_tokens(role)
        wanted: dict[tuple[str, str, str, str], str] = {}
        for document in documents:
            too_large = limit is not None and math.ceil(len(document) / CHARS_PER_INPUT_TOKEN) > limit
            if not too_large:  # `run` raises for these, as it always did
                wanted.setdefault(_answer_key(role, prompt, document), document)
        started_at = self._now()
        chosen = self._within_cap(role, prompt, wanted, started_at, summary)
        if not chosen:
            return summary
        if wait_seconds <= 0:  # no time left to wait for a batch: send nothing, leave the work
            return self._leave(role, chosen, summary)
        began = time.monotonic()
        summary.submitted = len(chosen)
        # Book the worst case in the ledger before sending, so a batch whose answers never come back
        # (a dropped connection, a killed job) still counts against the day's cap. The real costs
        # replace it when the results arrive; if they never do, it stays (ADR 0087).
        booking = self._book(role, prompt, chosen, started_at)
        outcomes = self._send(role, prompt, batcher, chosen, wait_seconds, summary, booking)
        if outcomes is None:
            return self._leave(role, chosen, summary)
        for name, (key, _) in chosen.items():
            outcome = outcomes.get(name)
            if outcome is None:
                self._answers[key] = BatchPendingError(_PENDING.format(role=role))
                summary.pending += 1
                continue
            self._answers[key] = self._collect(role, prompt, outcome, started_at, began)
            summary.answered += isinstance(self._answers[key], ModelResult)
        self._ledger.replace(booking, [])  # the real costs are recorded: drop the booking
        log_event(_log, "batch_collected", role=role, **vars(summary))
        return summary

    def _leave(
        self, role: str, chosen: dict[str, tuple[tuple[str, str, str, str], str]], summary: BatchSummary
    ) -> BatchSummary:
        """Leave every chosen document for the next run: `run` raises `BatchPendingError` for each."""
        for key, _ in chosen.values():
            self._answers[key] = BatchPendingError(_PENDING.format(role=role))
        summary.pending = len(chosen)
        return summary

    def _within_cap(
        self,
        role: str,
        prompt: Prompt,
        wanted: dict[tuple[str, str, str, str], str],
        at: datetime,
        summary: BatchSummary,
    ) -> dict[str, tuple[tuple[str, str, str, str], str]]:
        """Pick the requests whose worst cases, at the batch price, fit the role's remaining cap."""
        settings = self._config.roles[role]
        day = new_york_day(at)
        room = settings.cap_on(day) - self._ledger.spent(role, day)
        chosen: dict[str, tuple[tuple[str, str, str, str], str]] = {}
        for key, document in wanted.items():
            worst_case = self._worst_case(role, prompt, document) * BATCH_PRICE_FACTOR
            if summary.over_cap or worst_case > room:
                # The first request that does not fit stops the choosing, as it stops the job's loop in
                # the same order: nothing later is paid for only to be thrown away.
                self._answers[key] = SpendCapReachedError(
                    f"{role} has no room under its ${settings.cap_on(day)} daily cap for the next "
                    f"batched request (up to ${worst_case}). Stopping until tomorrow (New York time)."
                )
                summary.over_cap += 1
                continue
            room -= worst_case
            chosen[f"r{len(chosen)}"] = (key, document)
        if summary.over_cap:
            log_alert(_log, "spend_cap_reached", role=role, batch_requests_left_out=summary.over_cap)
        return chosen

    def _book(
        self,
        role: str,
        prompt: Prompt,
        chosen: dict[str, tuple[tuple[str, str, str, str], str]],
        at: datetime,
    ) -> UUID:
        """Record the batch's worst case, at the batch price, as one call; return its id."""
        settings = self._config.roles[role]
        worst = sum(
            (
                self._worst_case(role, prompt, document) * BATCH_PRICE_FACTOR
                for _, document in chosen.values()
            ),
            Decimal(0),
        )
        call = self._record(
            role, settings.provider, settings.model, prompt, TokenUsage(), time.monotonic(), at,
            "batch-booking", ModelCallStatus.ERROR, cost=worst,
        )  # fmt: skip
        return call.id

    def _send(
        self,
        role: str,
        prompt: Prompt,
        adapter: BatchAdapter,
        chosen: dict[str, tuple[tuple[str, str, str, str], str]],
        wait_seconds: float,
        summary: BatchSummary,
        booking: UUID,
    ) -> dict[str, Completion | ModelError | None] | None:
        """Submit, wait (at most `wait_seconds`, then cancel), and fetch the results; None if none can be."""
        settings = self._config.roles[role]
        sent = self._monotonic()
        try:
            batch_id = adapter.submit_batch(
                model=settings.model,
                prompt=prompt,
                documents={name: document for name, (_, document) in chosen.items()},
                max_tokens=settings.max_tokens,
                effort=settings.effort,
            )
        except ModelError as error:
            if isinstance(error, BatchRejectedError):  # clearly refused: no batch exists, nothing is owed
                log_event(_log, "batch_not_submitted", role=role, error=str(error))
                self._ledger.replace(booking, [])
            else:  # the batch may exist and be billed: keep the booking; the documents wait
                log_alert(_log, "batch_submit_uncertain", role=role, error=str(error))
            return None
        log_event(_log, "batch_submitted", role=role, batch_id=batch_id, requests=len(chosen))
        try:
            ended = self._wait(adapter, batch_id, sent + wait_seconds)
            if not ended:  # stop paying for work we cannot collect in time; what finished stays billed
                summary.timed_out = True
                adapter.cancel_batch(batch_id)
                ended = self._wait(adapter, batch_id, self._monotonic() + CANCEL_GRACE_SECONDS)
        except ModelError as error:  # the status check failed: end this stage cleanly; the booking stays
            log_alert(_log, "batch_status_failed", role=role, batch_id=batch_id, error=str(error))
            adapter.cancel_batch(batch_id)
            return None
        except BaseException:
            adapter.cancel_batch(batch_id)  # never leave a batch running that nobody will collect
            raise
        if not ended:
            log_alert(_log, "batch_not_collected", role=role, batch_id=batch_id)
            return None
        try:
            return adapter.batch_results(batch_id)
        except ModelError as error:  # the download failed: the booking stays, the documents wait
            log_alert(_log, "batch_results_failed", role=role, batch_id=batch_id, error=str(error))
            return None

    def _wait(self, adapter: BatchAdapter, batch_id: str, until: float) -> bool:
        while not adapter.batch_ended(batch_id):
            if self._monotonic() >= until:
                return False
            self._sleep(BATCH_POLL_SECONDS)
        return True

    def _collect(
        self,
        role: str,
        prompt: Prompt,
        outcome: Completion | ModelError,
        started_at: datetime,
        started: float,
    ) -> ModelResult | Exception:
        """Record one batched answer at the batch price and check it as `run` checks a direct one."""
        settings = self._config.roles[role]

        def record(
            model: str, usage: TokenUsage, request_id: str | None, status: ModelCallStatus
        ) -> ModelCall:
            return self._record(
                role, settings.provider, model, prompt, usage, started, started_at, request_id, status,
                price_factor=BATCH_PRICE_FACTOR,
            )  # fmt: skip

        if isinstance(outcome, ModelError):
            record(settings.model, outcome.usage, None, _status(outcome))
            return outcome
        if outcome.model != settings.model:
            record(outcome.model, outcome.usage, outcome.request_id, ModelCallStatus.MODEL_SWITCHED)
            return ModelSwitchedError(f"{role}: asked for {settings.model}, got {outcome.model}")
        try:
            data = _validated(outcome.text, prompt)
        except ModelOutputInvalidError as error:
            record(outcome.model, outcome.usage, outcome.request_id, ModelCallStatus.INVALID_OUTPUT)
            return error
        call = record(outcome.model, outcome.usage, outcome.request_id, ModelCallStatus.OK)
        return ModelResult(
            data=data,
            provider=settings.provider,
            model=outcome.model,
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            usage=outcome.usage,
            cost_usd=call.cost_usd,
            latency_ms=call.latency_ms,
            request_id=outcome.request_id,
            call_id=call.id,
        )

    def model_for(self, role: str) -> str:
        """Return the model `role` is configured to call."""
        return self._config.roles[role].model

    def _check_cap(self, role: str, prompt: Prompt, document: str, at: datetime) -> Decimal:
        """Stop if the next call could take the role past its cap; return that call's worst-case cost."""
        settings = self._config.roles[role]
        worst_case = self._worst_case(role, prompt, document)
        day = new_york_day(at)
        spent, cap = self._ledger.spent(role, day), settings.cap_on(day)  # a dated raise, or the usual cap
        if spent + worst_case > cap:
            log_alert(_log, "spend_cap_reached", role=role, spent_usd=str(spent), cap_usd=str(cap))
            raise SpendCapReachedError(
                f"{role} has spent ${spent} of its ${cap} daily cap; the next call could cost "
                f"${worst_case}. Stopping until tomorrow (New York time)."
            )
        return worst_case

    def _worst_case(self, role: str, prompt: Prompt, document: str) -> Decimal:
        """Return a call's worst-case cost at full price: a low-ball token estimate in, `max_tokens` out."""
        settings = self._config.roles[role]
        characters = len(prompt.system) + len(document) + len(json.dumps(prompt.output_schema))
        return cost_usd(
            self._config.pricing[settings.model],
            TokenUsage(input=math.ceil(characters / CHARS_PER_TOKEN_ESTIMATE), output=settings.max_tokens),
        )

    def _cost(self, model: str, usage: TokenUsage) -> Decimal:
        """Cost at the model's price; a model with no configured price is costed at the highest one."""
        price = self._config.pricing.get(model)
        if price:
            return cost_usd(price, usage)
        return max((cost_usd(p, usage) for p in self._config.pricing.values()), default=Decimal(0))

    def _record(
        self,
        role: str,
        provider: str,
        model: str,
        prompt: Prompt,
        usage: TokenUsage,
        started: float,
        started_at: datetime,
        request_id: str | None,
        status: ModelCallStatus,
        cost: Decimal | None = None,
        price_factor: Decimal = Decimal(1),
    ) -> ModelCall:
        if cost is None:
            cost = self._cost(model, usage) * price_factor
        call = ModelCall(
            role=role,
            provider=provider,
            model=model,
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            input_tokens=usage.input,
            output_tokens=usage.output,
            cache_read_tokens=usage.cache_read,
            cache_write_tokens=usage.cache_write,
            cost_usd=cost,
            latency_ms=int((time.monotonic() - started) * 1000),
            request_id=request_id,
            status=status,
            called_at=started_at,
            config_version=self._config.version,
        )
        self._ledger.record(call)
        log_event(_log, "model_call", **call.model_dump(mode="json", exclude={"id"}))
        return call


def _answer_key(role: str, prompt: Prompt, document: str) -> tuple[str, str, str, str]:
    return (role, prompt.id, prompt.version, hashlib.sha256(document.encode()).hexdigest())


def _status(error: ModelError) -> ModelCallStatus:
    statuses: dict[type[ModelError], ModelCallStatus] = {
        ModelRefusalError: ModelCallStatus.REFUSED,
        ModelTruncatedError: ModelCallStatus.TRUNCATED,
        ModelOutputInvalidError: ModelCallStatus.INVALID_OUTPUT,
    }
    return statuses.get(type(error), ModelCallStatus.ERROR)


def _validated(text: str, prompt: Prompt) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ModelOutputInvalidError(f"answer is not JSON: {error.msg}") from error
    validator = Draft202012Validator(prompt.output_schema)
    errors = sorted(validator.iter_errors(data), key=str)  # pyright: ignore[reportUnknownMemberType]
    if errors:
        raise ModelOutputInvalidError(f"answer breaks the output schema: {errors[0].message}")
    if not isinstance(data, dict):
        raise ModelOutputInvalidError("answer must be a JSON object")
    return data  # pyright: ignore[reportUnknownVariableType]
