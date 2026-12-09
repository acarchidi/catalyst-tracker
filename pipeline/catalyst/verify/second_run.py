"""The second-reading job: the verifier reads each release once; plain code compares (ADR 0018, part 2).

It runs only when the verifier's prompt has its own scores (the caller passes the gate's
problems). Each release the extractor read is read once per verifier prompt version and model,
and the reading is kept even when it found nothing, so a re-run spends nothing. Every
extracted catalyst on a read release then gets a `second_reading_agrees` row.

Every run compares every read release again from the stored readings, without a model call, so
a change to the comparison rules reaches claims already held on the next run (ADR 0062).
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, cast
from uuid import UUID

import httpx
from sqlalchemy import and_, delete, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from catalyst.db.tables import TABLES
from catalyst.extract.agent import ROLE, catalyst_claims, extract_catalysts, prefetch_extractions
from catalyst.extract.evaluate import VERIFY_EVALS, gate_problems
from catalyst.extract.filings import SecondReader, SpendGuard, filing_documents
from catalyst.extract.run import NEW_YORK
from catalyst.extract.text import document_text, read_visible
from catalyst.llm.client import (
    BatchPendingError,
    ModelClient,
    ModelError,
    SpendCapReachedError,
    batch_wait_seconds,
)
from catalyst.llm.config import ModelConfig
from catalyst.llm.prompts import load_prompt
from catalyst.logs import log_event
from catalyst.references import load_reference_data
from catalyst.resolve import ReferenceData, Status
from catalyst.schemas import Claim, ClaimCheck, CompanyDocument, DocumentReading, SourceDocument
from catalyst.snapshots import SnapshotStore, SnapshotStoreError
from catalyst.verify.incremental import Found, load_stamps, write_checks
from catalyst.verify.rules import Outcome
from catalyst.verify.second import CHECK, VERIFIER_PROMPT, VERIFIER_ROLE, Reading, compare, outcome_kind

OUTCOME_KINDS = ("agrees", "differs", "flagged", "no_second_events", "not_found")

_log = logging.getLogger(__name__)


@dataclass
class SecondReadingReport:
    """What one run did."""

    skipped: list[str] = field(default_factory=list[str])
    documents_read: int = 0
    documents_failed: int = 0
    documents_waiting: int = 0  # still waiting on a batch answer; the next run reads them
    claims_compared: int = 0
    claims_agreeing: int = 0
    # How each compared claim came out, by kind (`outcome_kind`): counts only, never what was read.
    outcomes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(OUTCOME_KINDS, 0))
    stopped: str | None = None
    stopped_for_time: bool = False  # the run's time ran out; the next run reads the rest (ADR 0064)
    filing_parts_read: int = 0  # parts of filings read a second time (ADR 0066)
    filings_paused: str | None = None  # filings wait for tomorrow's usual cap; not a failure

    def summary(self) -> dict[str, Any]:
        """Return the counts as plain JSON; what either reader said stays out (ADR 0034, ADR 0062)."""
        counts = {
            "skipped": self.skipped,
            "documents_read": self.documents_read,
            "documents_failed": self.documents_failed,
            "claims_compared": self.claims_compared,
            "claims_agreeing": self.claims_agreeing,
            "claims_by_outcome": dict(self.outcomes),
            "stopped_early": self.stopped,
        }
        if self.documents_waiting:
            counts["documents_waiting_for_batch"] = self.documents_waiting
        if self.filing_parts_read:
            counts["filing_parts_read"] = self.filing_parts_read
        if self.filings_paused:
            counts["filings_paused"] = self.filings_paused
        return counts | ({"stopped_for_time": True} if self.stopped_for_time else {})


def second_reading_problems(config: ModelConfig) -> list[str]:
    """Return why the second reading may not run yet; empty once its scores match (no exemption)."""
    prompt = load_prompt(*VERIFIER_PROMPT)
    return gate_problems(prompt, config.roles[VERIFIER_ROLE], VERIFY_EVALS, allow_unscored=False)


def current_reading(model: str) -> Any:
    """Select the verifier's readings made with its current prompt and with `model`."""
    reading = TABLES[DocumentReading]
    return and_(
        reading.c.agent == VERIFIER_ROLE,
        reading.c.prompt_id == VERIFIER_PROMPT[0],
        reading.c.prompt_version == VERIFIER_PROMPT[1],
        reading.c.model == model,
    )


def _extracted() -> Any:
    claim = TABLES[Claim]
    return and_(claim.c.agent == ROLE, claim.c.field.startswith("catalyst:"))


def _to_read(session: Session, model: str, limit: int) -> list[Any]:
    documents, claim, reading = TABLES[SourceDocument], TABLES[Claim], TABLES[DocumentReading]
    has_claims = exists().where(claim.c.source_document_id == documents.c.id, _extracted())
    done = exists().where(reading.c.source_document_id == documents.c.id, current_reading(model))
    # Filings are read part by part, by `SecondReader` (ADR 0066).
    query = (
        select(documents)
        .where(has_claims, ~done, ~filing_documents())
        .order_by(documents.c.published_at.desc())
        .limit(limit)
    )
    return list(session.execute(query).all())


def _record(
    session: Session, document_id: UUID, model: str, claims: list[Claim], proposed: int, at: datetime
) -> None:
    """Store the verifier's claims and the reading itself, together.

    The reading keeps how many events the verifier proposed; a proposal whose quote is not the
    source's words makes no claim, so fewer claims than that means lost quotes (ADR 0062).
    """
    if claims:
        session.execute(
            insert(TABLES[Claim]).values([c.model_dump() for c in claims]).on_conflict_do_nothing()
        )
    row = DocumentReading(
        source_document_id=document_id,
        agent=VERIFIER_ROLE,
        prompt_id=VERIFIER_PROMPT[0],
        prompt_version=VERIFIER_PROMPT[1],
        model=model,
        catalysts=proposed,
        read_at=at,
    )
    session.execute(insert(TABLES[DocumentReading]).values(**row.model_dump()).on_conflict_do_nothing())


def _value(raw: object) -> dict[str, Any]:
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else {}


def _reading(row: Any) -> Reading:
    value = _value(row.value)
    window = (value.get("window_start"), value.get("window_end"), value.get("window_precision"))
    return Reading(
        row.id,
        str(value.get("catalyst_type")),
        value.get("drug"),
        window,
        row.quote_start,
        row.quote_end,
        _problems(value),
    )


def _problems(value: dict[str, Any]) -> tuple[str, ...]:
    """Return the reader's own problems with a proposal; one with any, or no list at all, never vouches."""
    problems = value.get("problems")
    if not isinstance(problems, list):
        return ("problems_not_listed",)
    return tuple(str(problem) for problem in cast(list[object], problems))


def same_drug_rule(references: ReferenceData, company: UUID | None) -> Callable[[str, str], bool]:
    """Say whether two names are one drug of the document's one company in the reference tables."""

    def same(a: str, b: str) -> bool:
        if company is None:
            return False
        first, second = references.resolve_drug(a, company), references.resolve_drug(b, company)
        return first.status is second.status is Status.RESOLVED and first.id == second.id

    return same


def _clear_stale(session: Session, model: str) -> None:
    """Remove second-reading outcomes that no current reading supports (review of PR #34).

    After the verifier's prompt or model changes, a release keeps no outcome until the new
    reading reads it: the publish gate counts a missing row as not passing.
    """
    check, claim, reading = TABLES[ClaimCheck], TABLES[Claim], TABLES[DocumentReading]
    current = select(reading.c.source_document_id).where(current_reading(model))
    stale = select(claim.c.id).where(_extracted(), claim.c.source_document_id.not_in(current))
    session.execute(delete(check).where(check.c.check_name == CHECK, check.c.claim_id.in_(stale)))


def _compare_all(session: Session, model: str, at: datetime, report: SecondReadingReport) -> None:
    claim, reading, links = TABLES[Claim], TABLES[DocumentReading], TABLES[CompanyDocument]
    read = select(reading.c.source_document_id).where(current_reading(model))
    columns = (
        claim.c.id,
        claim.c.source_document_id,
        claim.c.agent,
        claim.c.value,
        claim.c.quote_start,
        claim.c.quote_end,
    )
    # A verifier claim counts only if this prompt and model made it. ModelClient refuses an answer
    # from any other model, so a claim's model is always the one its reading asked for.
    verifier = and_(
        claim.c.agent == VERIFIER_ROLE,
        claim.c.prompt_id == VERIFIER_PROMPT[0],
        claim.c.prompt_version == VERIFIER_PROMPT[1],
        claim.c.model == model,
    )
    rows = session.execute(
        select(*columns, claim.c.prompt_id, claim.c.prompt_version, claim.c.model).where(
            claim.c.source_document_id.in_(read), _extracted() | verifier
        )
    ).all()
    # Each extractor version's claims are compared on their own, so an older copy of an event
    # never competes with the current one for the same verifier claim (review of PR #34).
    first: defaultdict[tuple[UUID, str, str, str], list[Reading]] = defaultdict(list)
    second: defaultdict[UUID, list[Reading]] = defaultdict(list)
    for row in rows:
        if row.agent == ROLE:
            first[(row.source_document_id, row.prompt_id, row.prompt_version, row.model)].append(
                _reading(row)
            )
        else:  # flagged proposals are compared too, so the reason says so; they never vouch
            second[row.source_document_id].append(_reading(row))
    companies: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for row in session.execute(select(links.c.source_document_id, links.c.company_id)):
        companies[row.source_document_id].add(row.company_id)
    references = load_reference_data(session)
    found: list[Found] = []
    for (document, *_), readings in first.items():
        owners = companies.get(document, set())
        company = next(iter(owners)) if len(owners) == 1 else None
        for claim_id, result in compare(
            readings, second[document], same_drug_rule(references, company)
        ).items():
            found.append(Found(claim_id, result))
            report.claims_compared += 1
            report.claims_agreeing += result.outcome is Outcome.PASS
            report.outcomes[outcome_kind(result, second[document])] += 1
    write_checks(session, found, at, load_stamps(session, [CHECK]))  # only what changed (ADR 0064)


def _prefetch_second_readings(
    documents: Sequence[Any],
    store: SnapshotStore,
    client: ModelClient,
    deadline: float | None,
    clock: Callable[[], float],
) -> None:
    """Batch the second readings of the releases about to be read (ADR 0087)."""
    readings: list[tuple[str, date, str | None]] = []
    for row in documents:
        try:
            content = store.get(row.snapshot_key)
            visible, _ = read_visible(content, row.content_type)
            text = document_text(content, row.content_type)
        except (SnapshotStoreError, httpx.HTTPError):
            continue
        readings.append((text, row.published_at.astimezone(NEW_YORK).date(), visible))
    left = None if deadline is None else deadline - clock()
    prefetch_extractions(
        client,
        readings,
        wait_seconds=batch_wait_seconds(left),
        role=VERIFIER_ROLE,
        prompt_ref=VERIFIER_PROMPT,
    )


def run_second_reading(
    session_factory: sessionmaker[Session],
    store: SnapshotStore,
    client: ModelClient,
    config: ModelConfig,
    *,
    limit: int,
    now: Callable[[], datetime],
    gate: Callable[[ModelConfig], list[str]] = second_reading_problems,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    guard: SpendGuard | None = None,
) -> SecondReadingReport:
    """Read up to `limit` extracted releases a second time, then compare every read release.

    The verifier's model and gate come from `config`, the same config `client` calls with. When
    the gate reports a problem, nothing is read, and outcomes from older readings are removed.
    Past `deadline` (a `clock` reading) no further release is read; the comparison still runs,
    and the next run reads the rest (ADR 0064). Fully read filings follow the releases, each read
    only in the parts that hold an extractor claim, within `guard` (ADR 0066).
    """
    model = config.roles[VERIFIER_ROLE].model
    problems = gate(config)
    report = SecondReadingReport(skipped=problems)
    with session_factory.begin() as session:
        _clear_stale(session, model)
    if problems:
        log_event(_log, "second_reading_skipped", problems=problems)
        return report
    with session_factory() as session:
        documents = _to_read(session, model, limit)
    # With batching, the wait for the batch was limited by the deadline, and answers already paid for
    # are stored regardless; the filings pass below still keeps `deadline` (ADR 0087).
    release_deadline = None if client.batching else deadline
    if client.batching:
        _prefetch_second_readings(documents, store, client, deadline, clock)
    for row in documents:
        if release_deadline is not None and clock() > release_deadline:
            report.stopped_for_time = True
            break
        published = row.published_at.astimezone(NEW_YORK).date()
        try:
            content = store.get(row.snapshot_key)
            visible, differs = read_visible(content, row.content_type)
            reading = extract_catalysts(
                client,
                document_text(content, row.content_type),
                published,
                visible=visible,
                differs=differs,
                role=VERIFIER_ROLE,
                prompt_ref=VERIFIER_PROMPT,
            )
        except SpendCapReachedError as error:
            report.stopped = str(error)
            break
        except BatchPendingError:  # no batch answer this run: not a failed read; the next run goes on
            report.documents_waiting += 1
            continue
        except (ModelError, SnapshotStoreError, httpx.HTTPError) as error:
            report.documents_failed += 1
            log_event(_log, "second_reading_failed", source_key=row.source_key, error=type(error).__name__)
            continue
        at = now()
        claims = catalyst_claims(reading, UUID(str(row.id)), at, agent=VERIFIER_ROLE)
        with session_factory.begin() as session:
            _record(session, UUID(str(row.id)), model, claims, len(reading.catalysts), at)
        report.documents_read += 1
    if report.stopped is None and not report.stopped_for_time:

        def out_of_time() -> bool:
            return deadline is not None and clock() > deadline

        reader = SecondReader(
            session_factory, store, client, model, VERIFIER_ROLE, VERIFIER_PROMPT, now, out_of_time, guard
        )
        filings = reader.run(limit)
        report.documents_read += filings.documents_read
        report.documents_failed += filings.documents_failed
        report.filing_parts_read = filings.parts_read
        report.stopped = filings.stopped
        report.filings_paused = filings.paused
        report.stopped_for_time = filings.stopped_for_time
    with session_factory.begin() as session:
        _compare_all(session, model, now(), report)
    log_event(_log, "second_reading_done", **report.summary())
    return report
