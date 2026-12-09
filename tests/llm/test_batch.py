"""Batched model calls (ADR 0087): half price, the cap checked before sending, nothing paid twice."""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

import pytest

from catalyst.llm.client import (
    BatchPendingError,
    BatchRejectedError,
    Completion,
    ModelCallError,
    ModelClient,
    ModelError,
    ModelRefusalError,
    SpendCapReachedError,
    batch_wait_seconds,
)
from catalyst.llm.ledger import InMemoryLedger
from catalyst.llm.pricing import TokenUsage
from catalyst.llm.prompts import Prompt

from .test_client import CONFIG, GOOD_JSON, NOW, PROMPT

ROLE = "extractor"


def _done(**usage: int) -> Completion:
    usage = {"input": 10_000, "output": 500} | usage
    return Completion(GOOD_JSON, "claude-sonnet-5-5", "req_b", "end_turn", TokenUsage(**usage))


@dataclass
class FakeBatcher:
    """A fake batch API: `answers` maps a document to what its request returns (None: no answer)."""

    name: str = "fake"
    answers: dict[str, Completion | ModelError | None] = field(
        default_factory=dict[str, Completion | ModelError | None]
    )
    finishes_after_polls: int = 0  # polls before the batch ends; a large number means "never"
    submitted: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    cancelled: int = 0
    direct_calls: int = 0
    polls: int = 0
    submit_error: ModelError | None = None  # sending the batch fails
    status_error: bool = False  # the status check fails, as a dropped connection would
    results_error: bool = False  # the results download fails
    on_poll: Callable[[], None] | None = None

    def complete(
        self, *, model: str, prompt: Prompt, document: str, max_tokens: int, effort: str | None
    ) -> Completion:
        self.direct_calls += 1
        return _done()

    def submit_batch(
        self, *, model: str, prompt: Prompt, documents: dict[str, str], max_tokens: int, effort: str | None
    ) -> str:
        if self.submit_error:
            raise self.submit_error
        self.submitted.append(dict(documents))
        return f"batch_{len(self.submitted)}"

    def batch_ended(self, batch_id: str) -> bool:
        self.polls += 1
        if self.on_poll:
            self.on_poll()
        if self.status_error:
            raise ModelCallError("could not reach Anthropic")
        return self.cancelled > 0 or self.polls > self.finishes_after_polls

    def batch_results(self, batch_id: str) -> dict[str, Completion | ModelError | None]:
        if self.results_error:
            raise ModelCallError("could not reach Anthropic")
        documents = self.submitted[-1]
        return {name: self.answers.get(document, _done()) for name, document in documents.items()}

    def cancel_batch(self, batch_id: str) -> None:
        self.cancelled += 1


class Clock:
    """Fake time: sleeping advances it, so a wait of minutes takes no real time."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


def _client(
    adapter: FakeBatcher, ledger: InMemoryLedger | None = None, *, batch: bool = True
) -> tuple[ModelClient, InMemoryLedger]:
    clock, ledger = Clock(), ledger or InMemoryLedger()
    client = ModelClient(
        CONFIG, {"fake": adapter}, ledger, now=lambda: NOW, batch=batch, sleep=clock.sleep, monotonic=clock
    )
    return client, ledger


def test_a_batched_answer_is_costed_at_half_price_and_handed_to_run() -> None:
    adapter = FakeBatcher()
    client, ledger = _client(adapter)
    summary = client.prefetch(ROLE, PROMPT, ["doc one", "doc two"], wait_seconds=600)
    assert (summary.submitted, summary.answered) == (2, 2)
    assert [c.cost_usd for c in ledger.calls] == [Decimal("0.0125")] * 2  # half of $0.025
    result = client.run(ROLE, PROMPT, "doc one")
    assert result.data["mentions_pdufa"] is True
    assert result.cost_usd == Decimal("0.0125")
    assert len(ledger.calls) == 2  # handing out the answer records nothing more
    assert adapter.direct_calls == 0


def test_cache_tokens_are_costed_at_half_their_prices_too() -> None:
    client, ledger = _client(
        FakeBatcher(answers={"d": _done(input=1000, output=100, cache_read=8000, cache_write=700)})
    )
    client.prefetch(ROLE, PROMPT, ["d"], wait_seconds=600)
    # (1000 x 2 + 100 x 10 + 8000 x 0.10 + 700 x 2.50) / 1e6, halved
    assert ledger.calls[0].cost_usd == Decimal("0.0027750")
    assert (ledger.calls[0].cache_read_tokens, ledger.calls[0].cache_write_tokens) == (8000, 700)


def test_only_requests_whose_worst_case_fits_the_remaining_cap_are_sent() -> None:
    adapter = FakeBatcher()
    ledger = InMemoryLedger()
    # One request: up to 1000 output tokens x $10 per million, plus a few input tokens, halved: about $0.005.
    ledger.add_spend(ROLE, NOW, Decimal("0.985"))  # leaves $0.015 of the $1.00 cap: room for two, not three
    client, _ = _client(adapter, ledger)
    summary = client.prefetch(ROLE, PROMPT, ["a", "b", "c"], wait_seconds=600)
    assert (summary.submitted, summary.over_cap) == (2, 1)
    assert list(adapter.submitted[0].values()) == ["a", "b"]
    with pytest.raises(SpendCapReachedError):
        client.run(ROLE, PROMPT, "c")  # the role stops; no full-price call, no other model
    assert adapter.direct_calls == 0


def test_a_role_with_no_room_sends_nothing() -> None:
    adapter = FakeBatcher()
    ledger = InMemoryLedger()
    ledger.add_spend(ROLE, NOW, Decimal("1.00"))
    client, _ = _client(adapter, ledger)
    client.prefetch(ROLE, PROMPT, ["a"], wait_seconds=600)
    assert adapter.submitted == []
    with pytest.raises(SpendCapReachedError):
        client.run(ROLE, PROMPT, "a")


def test_results_go_to_the_right_document_whatever_their_order() -> None:
    other = json.dumps({"mentions_pdufa": False, "quote": "no date"})
    adapter = FakeBatcher(
        answers={
            "second": Completion(other, "claude-sonnet-5-5", "r2", "end_turn", TokenUsage(input=1, output=1))
        }
    )
    client, _ = _client(adapter)
    client.prefetch(ROLE, PROMPT, ["first", "second", "third"], wait_seconds=600)
    assert client.run(ROLE, PROMPT, "second").data["quote"] == "no date"
    assert client.run(ROLE, PROMPT, "first").data["quote"] == "PDUFA date November 30th"
    assert client.run(ROLE, PROMPT, "third").data["mentions_pdufa"] is True


def test_errored_expired_or_cancelled_requests_are_not_billed_and_wait_for_the_next_run() -> None:
    adapter = FakeBatcher(answers={"bad": None})
    client, ledger = _client(adapter)
    summary = client.prefetch(ROLE, PROMPT, ["good", "bad"], wait_seconds=600)
    assert (summary.answered, summary.pending) == (1, 1)
    assert len(ledger.calls) == 1  # only the answered request cost anything
    with pytest.raises(BatchPendingError):
        client.run(ROLE, PROMPT, "bad")
    assert adapter.direct_calls == 0
    # The next run sends only what is still undone, once.
    next_adapter = FakeBatcher()
    again, _ = _client(next_adapter)
    again.prefetch(ROLE, PROMPT, ["bad"], wait_seconds=600)
    assert list(next_adapter.submitted[0].values()) == ["bad"]


def test_a_refusal_in_a_batch_is_costed_and_raised_like_a_direct_one() -> None:
    adapter = FakeBatcher(
        answers={"d": ModelRefusalError("declined", usage=TokenUsage(input=1000, output=0))}
    )
    client, ledger = _client(adapter)
    client.prefetch(ROLE, PROMPT, ["d"], wait_seconds=600)
    assert [c.status for c in ledger.calls] == ["refused"]
    assert ledger.calls[0].cost_usd == Decimal("0.001")
    with pytest.raises(ModelRefusalError):
        client.run(ROLE, PROMPT, "d")


def test_a_batch_that_outlasts_the_wait_is_cancelled_and_nothing_is_recorded() -> None:
    adapter = FakeBatcher(finishes_after_polls=10_000)
    # The fake ends a batch once cancelled, with every request cancelled (no answer).
    adapter.answers = {"a": None, "b": None}
    client, ledger = _client(adapter)
    summary = client.prefetch(ROLE, PROMPT, ["a", "b"], wait_seconds=60)
    assert summary.timed_out
    assert adapter.cancelled == 1
    assert ledger.calls == []
    for document in ("a", "b"):
        with pytest.raises(BatchPendingError):
            client.run(ROLE, PROMPT, document)


def test_work_finished_before_the_cancel_is_kept_and_paid_once() -> None:
    adapter = FakeBatcher(finishes_after_polls=10_000, answers={"b": None})
    client, ledger = _client(adapter)
    summary = client.prefetch(ROLE, PROMPT, ["a", "b"], wait_seconds=60)
    assert (summary.timed_out, summary.answered, summary.pending) == (True, 1, 1)
    assert len(ledger.calls) == 1
    assert client.run(ROLE, PROMPT, "a").cost_usd == Decimal("0.0125")


def test_no_time_left_sends_nothing() -> None:
    adapter = FakeBatcher()
    client, ledger = _client(adapter)
    client.prefetch(ROLE, PROMPT, ["a"], wait_seconds=0)
    assert adapter.submitted == []
    assert ledger.calls == []
    with pytest.raises(BatchPendingError):
        client.run(ROLE, PROMPT, "a")


def test_without_batching_prefetch_does_nothing_and_run_calls_directly() -> None:
    adapter = FakeBatcher()
    client, _ = _client(adapter, batch=False)
    assert client.prefetch(ROLE, PROMPT, ["a"], wait_seconds=600).submitted == 0
    client.run(ROLE, PROMPT, "a")
    assert adapter.direct_calls == 1
    assert adapter.submitted == []


def test_wait_is_what_is_left_less_a_margin_and_never_negative() -> None:
    assert batch_wait_seconds(None) == 900
    assert batch_wait_seconds(10_000) == 900
    assert batch_wait_seconds(400) == 220
    assert batch_wait_seconds(100) == 0


def test_the_worst_case_is_booked_while_the_batch_runs_and_replaced_by_the_real_cost() -> None:
    adapter = FakeBatcher(finishes_after_polls=2)
    client, ledger = _client(adapter)
    seen: list[Decimal] = []
    adapter.on_poll = lambda: seen.append(ledger.spent(ROLE, NOW.date()))
    client.prefetch(ROLE, PROMPT, ["a", "b"], wait_seconds=600)
    worst = client._worst_case(ROLE, PROMPT, "a")  # pyright: ignore[reportPrivateUsage]
    assert seen
    assert set(seen) == {worst * 2 * Decimal("0.5")}  # two requests at half their worst case, all the while
    assert ledger.spent(ROLE, NOW.date()) == Decimal("0.025")  # then only the real costs: 2 x 0.0125


def test_errored_and_expired_requests_drop_their_booking_to_zero() -> None:
    adapter = FakeBatcher(answers={"bad": None})
    client, ledger = _client(adapter)
    client.prefetch(ROLE, PROMPT, ["good", "bad"], wait_seconds=600)
    assert ledger.spent(ROLE, NOW.date()) == Decimal("0.0125")  # only the answered request


def test_a_batch_whose_results_never_arrive_keeps_its_booking_for_the_next_run_that_day() -> None:
    adapter = FakeBatcher(results_error=True)
    client, ledger = _client(adapter)
    client.prefetch(ROLE, PROMPT, ["a", "b"], wait_seconds=600)
    booked = ledger.spent(ROLE, NOW.date())
    assert booked == client._worst_case(ROLE, PROMPT, "a") * 2 * Decimal("0.5")  # pyright: ignore[reportPrivateUsage]
    # A later run the same day, on the same ledger, sees it: with the rest of the cap used, nothing goes out.
    ledger.add_spend(ROLE, NOW, Decimal("1.00") - booked)
    later = FakeBatcher()
    again, _ = _client(later, ledger)
    again.prefetch(ROLE, PROMPT, ["c"], wait_seconds=600)
    assert later.submitted == []


def test_a_cancel_that_does_not_settle_keeps_the_booking() -> None:
    class Stubborn(FakeBatcher):
        def batch_ended(self, batch_id: str) -> bool:
            return False

    adapter = Stubborn()
    client, ledger = _client(adapter)
    client.prefetch(ROLE, PROMPT, ["a"], wait_seconds=60)
    assert ledger.spent(ROLE, NOW.date()) > 0
    assert [c.cost_usd for c in ledger.calls] == [ledger.spent(ROLE, NOW.date())]


@pytest.mark.parametrize("failing", ["status_error", "results_error"])
def test_a_failed_status_check_or_download_ends_the_stage_cleanly(failing: str) -> None:
    adapter = FakeBatcher(**{failing: True})  # type: ignore[arg-type]
    client, ledger = _client(adapter)
    summary = client.prefetch(ROLE, PROMPT, ["a", "b"], wait_seconds=600)  # raises nothing
    assert summary.pending == 2
    assert ledger.spent(ROLE, NOW.date()) > 0  # booked, not lost
    for document in ("a", "b"):
        with pytest.raises(BatchPendingError):
            client.run(ROLE, PROMPT, document)
    assert adapter.direct_calls == 0


def test_choosing_stops_at_the_first_request_that_does_not_fit() -> None:
    adapter = FakeBatcher()
    ledger = InMemoryLedger()
    ledger.add_spend(ROLE, NOW, Decimal("0.98"))  # $0.02 of room: a small request fits, the big one does not
    client, _ = _client(adapter, ledger)
    big = "x" * 100_000  # about $0.04 at the batch price: over the room, yet under the input limit
    summary = client.prefetch(ROLE, PROMPT, ["a", big, "c"], wait_seconds=600)
    assert list(adapter.submitted[0].values()) == ["a"]  # "c" is not paid for and then thrown away
    assert (summary.submitted, summary.over_cap) == (1, 2)
    for document in (big, "c"):
        with pytest.raises(SpendCapReachedError):
            client.run(ROLE, PROMPT, document)


def test_a_clear_rejection_releases_the_booking() -> None:
    client, ledger = _client(FakeBatcher(submit_error=BatchRejectedError("HTTP 400")))
    summary = client.prefetch(ROLE, PROMPT, ["a"], wait_seconds=600)
    assert summary.pending == 1
    assert ledger.spent(ROLE, NOW.date()) == 0  # nothing was created, so nothing is owed
    with pytest.raises(BatchPendingError):
        client.run(ROLE, PROMPT, "a")


@pytest.mark.parametrize("error", [ModelCallError("HTTP 500"), ModelCallError("could not reach Anthropic")])
def test_an_uncertain_submit_keeps_the_booking_and_alerts(
    error: ModelError, caplog: pytest.LogCaptureFixture
) -> None:
    client, ledger = _client(FakeBatcher(submit_error=error))
    with caplog.at_level(logging.INFO, logger="catalyst"):
        summary = client.prefetch(ROLE, PROMPT, ["a", "b"], wait_seconds=600)
    assert summary.pending == 2  # the documents wait for the next run
    assert ledger.spent(ROLE, NOW.date()) > 0  # a batch may exist: it counts against the cap
    assert any(
        r.getMessage() == "batch_submit_uncertain" and r.levelno == logging.ERROR for r in caplog.records
    )
    with pytest.raises(BatchPendingError):
        client.run(ROLE, PROMPT, "a")
