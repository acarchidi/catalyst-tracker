"""The nightly extraction via batches stores the same claims as the direct path (ADR 0087)."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from catalyst.db.tables import TABLES
from catalyst.extract.run import extract_documents
from catalyst.llm.client import Completion, ModelCallError, ModelClient, ModelError
from catalyst.llm.ledger import InMemoryLedger
from catalyst.llm.pricing import TokenUsage
from catalyst.llm.prompts import Prompt
from catalyst.schemas import Claim, DocumentReading
from catalyst.snapshots import LocalSnapshotStore

from .test_run import ANSWER, NOW, _config, _document  # pyright: ignore[reportPrivateUsage]


@dataclass
class _Both:
    """One set of scripted answers, served directly or as a batch, with every call counted."""

    name: str = "fake"
    ends: bool = True
    status_error: bool = False
    direct: list[str] = field(default_factory=list[str])
    batches: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    cancelled: int = 0

    def _answer(self) -> Completion:
        return Completion(
            json.dumps(ANSWER), "claude-sonnet-5-5", "r", "end_turn", TokenUsage(input=500, output=100)
        )

    def complete(
        self, *, model: str, prompt: Prompt, document: str, max_tokens: int, effort: str | None
    ) -> Completion:
        self.direct.append(document)
        return self._answer()

    def submit_batch(
        self, *, model: str, prompt: Prompt, documents: dict[str, str], max_tokens: int, effort: str | None
    ) -> str:
        self.batches.append(dict(documents))
        return "b"

    def batch_ended(self, batch_id: str) -> bool:
        if self.status_error:
            raise ModelCallError("could not reach Anthropic")
        return self.ends or self.cancelled > 0

    def batch_results(self, batch_id: str) -> dict[str, Completion | ModelError | None]:
        done = self.ends
        return {name: self._answer() if done else None for name in self.batches[-1]}

    def cancel_batch(self, batch_id: str) -> None:
        self.cancelled += 1


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _client(adapter: _Both, ledger: InMemoryLedger, *, batch: bool) -> ModelClient:
    clock = _Clock()
    return ModelClient(
        _config(), {"fake": adapter}, ledger, now=lambda: NOW, batch=batch, sleep=clock.sleep, monotonic=clock
    )


def _stored(factory: sessionmaker[Session]) -> list[dict[str, Any]]:
    """Everything the job keeps, without ids and times."""
    drop = {"id", "extracted_at", "created_at", "read_at"}
    with factory() as session:
        claims = [dict(row._mapping) for row in session.execute(select(TABLES[Claim]))]  # pyright: ignore[reportPrivateUsage]
        readings = [dict(row._mapping) for row in session.execute(select(TABLES[DocumentReading]))]  # pyright: ignore[reportPrivateUsage]
    rows = [{k: v for k, v in row.items() if k not in drop} for row in claims + readings]
    return sorted(rows, key=repr)


def _wipe(factory: sessionmaker[Session]) -> None:
    with factory.begin() as session:
        session.execute(delete(TABLES[Claim]))
        session.execute(delete(TABLES[DocumentReading]))


def test_batch_and_direct_paths_store_the_same_claims(
    session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    store = LocalSnapshotStore(tmp_path)
    for key in ("a", "b", "c"):
        _document(store, session_factory, key, "8-K EX-99.1")
    batched, direct = _Both(), _Both()
    batch_ledger, direct_ledger = InMemoryLedger(), InMemoryLedger()
    report = extract_documents(
        session_factory, store, _client(batched, batch_ledger, batch=True), limit=10, now=lambda: NOW
    )
    from_batch = _stored(session_factory)
    assert len(batched.batches) == 1
    assert len(batched.batches[0]) == 3
    assert batched.direct == []
    _wipe(session_factory)
    direct_report = extract_documents(
        session_factory, store, _client(direct, direct_ledger, batch=False), limit=10, now=lambda: NOW
    )
    assert len(direct.direct) == 3
    assert direct.batches == []
    assert from_batch == _stored(session_factory)
    assert len(from_batch) == 3  # one claim each
    assert report.summary() == direct_report.summary()
    # Same answers, half the price.
    assert batch_ledger.spent("extractor", NOW.date()) * 2 == direct_ledger.spent("extractor", NOW.date())
    assert batch_ledger.spent("extractor", NOW.date()) > Decimal(0)


def test_a_batch_that_times_out_leaves_the_documents_and_the_next_run_stores_each_once(
    session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    store = LocalSnapshotStore(tmp_path)
    for key in ("a", "b"):
        _document(store, session_factory, key, "8-K EX-99.1")
    stuck = _Both(ends=False)
    ledger = InMemoryLedger()
    # Ten minutes from the stage's deadline: the wait is 7 minutes, then the batch is cancelled.
    report = extract_documents(
        session_factory,
        store,
        _client(stuck, ledger, batch=True),
        limit=10,
        now=lambda: NOW,
        deadline=datetime(2026, 10, 17, 12, 10, tzinfo=UTC),
    )
    assert stuck.cancelled == 1
    assert stuck.direct == []
    assert _stored(session_factory) == []  # nothing stored, nothing recorded as read
    assert ledger.calls == []  # nothing paid
    assert [d.waiting for d in report.documents] == [True, True]  # waiting, not failed
    assert report.summary()["documents_failed"] == 0
    # Next run: the batch finishes; each document is stored once, and a third run does nothing.
    working = _Both()
    extract_documents(session_factory, store, _client(working, ledger, batch=True), limit=10, now=lambda: NOW)
    assert len(working.batches[0]) == 2
    assert len(_stored(session_factory)) == 2
    again = _Both()
    extract_documents(session_factory, store, _client(again, ledger, batch=True), limit=10, now=lambda: NOW)
    assert again.batches == []
    assert again.direct == []
    assert len(_stored(session_factory)) == 2


def test_a_batched_run_at_its_cap_reads_nothing_and_stops(
    session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    store = LocalSnapshotStore(tmp_path)
    _document(store, session_factory, "a", "8-K EX-99.1")
    ledger = InMemoryLedger()
    ledger.add_spend("extractor", NOW, Decimal("5"))
    adapter = _Both()
    report = extract_documents(
        session_factory, store, _client(adapter, ledger, batch=True), limit=10, now=lambda: NOW
    )
    assert adapter.batches == []
    assert adapter.direct == []
    assert report.stopped is not None
    assert "cap" in report.stopped


def test_a_failed_status_check_leaves_the_releases_for_the_next_run_without_crashing_the_job(
    session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    store = LocalSnapshotStore(tmp_path)
    for key in ("a", "b"):
        _document(store, session_factory, key, "8-K EX-99.1")
    broken = _Both(status_error=True)
    ledger = InMemoryLedger()
    report = extract_documents(
        session_factory, store, _client(broken, ledger, batch=True), limit=10, now=lambda: NOW
    )
    assert _stored(session_factory) == []
    assert broken.direct == []
    assert ledger.spent("extractor", NOW.date()) > 0  # booked, so the next run that day sees it
    summary = report.summary()
    assert summary["documents_failed"] == 0  # waiting on a batch is not a failed read
    assert summary["documents_waiting_for_batch"] == 2
    assert summary["documents_read"] == 0
