"""The check `safe_to_write`: can the writer place a claim without guessing? (ADR 0018, part 5b).

Plain code over the claim, its matches, and the published catalysts. It fails, with the reason,
when a person must decide:
- the claim fits more than one published catalyst, or one except for the indication;
- a new event's drug role is not clear from the quote;
- its window does not overlap the published one's (a slip, or another event?), unless the two
  sources have the same tier and were published on different New York days: the newest wins
  (spec: Which claim wins; ADR 0069). Never for an event type with several dated steps (a
  merger's vote, waiting period, tender, and close): there a person always decides;
- it outranks the published source and would change the date, but its window has already ended
  while the published one has not (B2), or either end would move more than 6 months, unless the
  new window lies inside the old one (spec: Change sanity);
- a source of the same rank gives other dates for the same event: another claim not yet
  published (both wait), or the published one's source (CP4 review, O2). A tie decides nothing;
- it outranks a published merger or acquisition and would move its close window, and its quote
  dates another step of the deal (a vote, a waiting period or regulatory clearance, a tender
  offer's expiry, a record date) or has no closing words for the deal (ADR 0083,
  `catalyst.publish.deal_steps`). It is listed beside any other reason, so a person approving a
  move sees it. Only the automatic move is blocked: a person may approve it.

Against a published catalyst, every failing reason is given, in order, joined by "; ". When one
of them is a date move or a window that does not overlap, both windows follow ("(from
2027-01-01..2027-12-31 to 2026-10-01..2026-12-31)"). A person's approval names that whole text,
so it lifts nothing once the published window or any other reason changes (Opus review of PR
#84, B1 and B2).

Anything else passes, including a claim that loses to the published source: it writes nothing.

Its job runs before the decisions, so `decide-claims` sees every hold. The writer computes it
again as it writes, against the catalysts as that run leaves them, and stores what changed.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import combinations
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from catalyst.company_drugs import stated_drugs
from catalyst.db.tables import TABLES
from catalyst.extract.agent import EXTRACTOR_PROMPT, ROLE
from catalyst.extract.run import NEW_YORK
from catalyst.logs import log_event
from catalyst.publish.deal_steps import deal_step_hold, is_deal_step_hold
from catalyst.publish.gate import WRITER_CHECK
from catalyst.publish.live import (
    Key,
    LiveCatalyst,
    Place,
    Rank,
    claim_key,
    claim_value,
    load_live,
    ranks_above,
)
from catalyst.schemas import (
    CatalystType,
    CheckOutcome,
    Claim,
    Drug,
    DrugName,
    DrugRole,
    SourceDocument,
    SourceTier,
)
from catalyst.verify.incremental import Found, load_stamps, write_checks
from catalyst.verify.rules import CheckResult, Match, months_after
from catalyst.verify.run import load_matches

MOVE_MONTHS = 6  # spec, Change sanity: a date that moves more than 6 months always goes to review
NO_EVENT = "the claim names no single company and type"
ROLE_UNCLEAR = "the quote does not make clear whether the drug is tested alone or in combination"
NOT_OVERLAPPING = "the window does not overlap the published one"
# Event types whose one entry has several dated steps a release may name alone; recency never
# moves a window that does not overlap for these (ADR 0069, decision 1).
SEVERAL_STEPS = frozenset({CatalystType.MERGER_ACQUISITION})
PASSED = "the new window has already passed"
TOO_FAR = "the date would move more than 6 months"
TIED = "a source of the same rank gives other dates for this event"
# Holds a person's approval may lift: each asks only yes or no about the claim's own dates
# (ADR 0042). The others need a choice the writer would otherwise guess (which catalyst, which
# drug role, which of two tied sources), or are never right (a passed window), so an approval
# leaves them held.
PERSON_MAY_APPROVE: frozenset[str] = frozenset({NOT_OVERLAPPING, TOO_FAR})
_WINDOWS = " (from "


def _may_approve(part: str) -> bool:
    return part in PERSON_MAY_APPROVE or is_deal_step_hold(part)


def person_may_approve(reason: str) -> bool:
    """Say whether a person may lift this `safe_to_write` reason: each part is a yes-or-no date hold.

    A deal-step hold (ADR 0083) is one too: it asks whether the claim's date is the deal's close.
    """
    parts = reason.split(_WINDOWS, 1)[0].split("; ")
    return all(_may_approve(part) for part in parts)


_JOIN = (
    r"(?:in\s+combination\s+with|combined\s+with|plus|\+|together\s+with|added\s+to|co-?administered\s+with)"
)
_COMBINATION = re.compile(
    r"\bcombination|\bcombined\b|\bplus\b|\+|\btogether\s+with\b|\badded\s+to\b|\bco-?administered\b",
    re.IGNORECASE,
)
_ALONE = re.compile(r"\bmonotherapy\b|\balone\b", re.IGNORECASE)
# Words that say a regimen or a combination without saying which drug is in it (round 2, O1).
_UNCLEAR = re.compile(
    r"\bdoublets?\b|\btriplets?\b|\bregimens?\b|\bbackbones?\b|\bin\s+addition\s+to\b|\bon\s+top\s+of\b",
    re.IGNORECASE,
)
_WITH = re.compile(r"\bwith\s+", re.IGNORECASE)
# A code name, as the resolver reads one: letters, an optional dash or space, then digits (AB-123).
_CODE_NAME = re.compile(r"[A-Z]{1,6}[\s\-\u2010-\u2015]?\d{2,6}[A-Z]?(?!\w)")

_log = logging.getLogger(__name__)


def _with_another_drug(quote: str, other_drugs: frozenset[str]) -> bool:
    """Say whether "with" is followed by another drug on file, or by a code name."""
    for found in _WITH.finditer(quote):
        after = quote[found.end() :]
        if _CODE_NAME.match(after):
            return True
        words = after.casefold()
        if any(
            words.startswith(name) and not words[len(name) : len(name) + 1].isalnum() for name in other_drugs
        ):
            return True
    return False


def _role_of_several(
    quote: str, names: list[str], combined: bool, other_drugs: frozenset[str]
) -> DrugRole | None:
    """Return the one role of a claim whose drug words state several drugs (ADR 0060, part 3).

    Words that combine them ("A plus B", "A with B") give `in_combination` only when the quote
    joins two of them the same way and nothing says "alone"; never `alone`. A list ("A and B")
    gives `alone` for each only when the quote speaks of no combination at all.
    """
    if _UNCLEAR.search(quote):
        return None
    any_name = "|".join(
        r"[\s\-\u2010-\u2015]*".join(map(re.escape, re.findall(r"[^\W_]+", n))) for n in names
    )
    joined = re.search(
        rf"(?<!\w)(?:{any_name})\s*,?\s*(?:{_JOIN}|with)\s*(?:{any_name})(?!\w)", quote, re.IGNORECASE
    )
    if combined:
        return DrugRole.IN_COMBINATION if joined and not _ALONE.search(quote) else None
    plain = not (joined or _COMBINATION.search(quote) or _with_another_drug(quote, other_drugs))
    return DrugRole.ALONE if plain else None


def drug_role(quote: str, drug: str | None, other_drugs: frozenset[str]) -> DrugRole | None:
    """Return the drug's role as the quote states it, or None when a person must decide.

    A quote with no combination words names no combination, so the link is `alone`. A quote with
    combination words gives `in_combination` only when they join the drug itself ("X plus Y",
    "Y in combination with X") and nothing says "alone" or "monotherapy". A regimen word
    (doublet, triplet, regimen, backbone, "in addition to", "on top of"), or "with" before another
    drug on file (`other_drugs`, case-folded) or a code name, is unclear too. Drug words that
    state several drugs are read by `_role_of_several`.
    """
    stated = stated_drugs(drug) if drug else None
    if stated is not None and len(stated.drugs) > 1:
        return _role_of_several(quote, [d[0].name for d in stated.drugs], stated.combined, other_drugs)
    if _UNCLEAR.search(quote) or _with_another_drug(quote, other_drugs):
        return None
    combined, alone = _COMBINATION.search(quote), _ALONE.search(quote)
    if not combined:
        return DrugRole.ALONE
    if alone or not drug or not drug.strip():
        return None
    name = r"\s+".join(map(re.escape, drug.split()))
    joined = rf"(?<!\w){name}(?!\w)\s*,?\s*{_JOIN}|{_JOIN}\s*(?<!\w){name}(?!\w)"
    return DrugRole.IN_COMBINATION if re.search(joined, quote, re.IGNORECASE) else None


def window_of(value: object) -> tuple[date, date] | None:
    """Return a claim's window, or None when it has none."""
    stated = claim_value(value)
    try:
        return date.fromisoformat(stated["window_start"]), date.fromisoformat(stated["window_end"])
    except (KeyError, TypeError, ValueError):
        return None


def overlap(a: tuple[date, date], b: tuple[date, date]) -> bool:
    """Say whether two windows share at least one day."""
    return a[0] <= b[1] and b[0] <= a[1]


def too_far(old: tuple[date, date], new: tuple[date, date]) -> bool:
    """Say whether a move takes either end more than 6 months; a narrowing never does."""
    if old[0] <= new[0] and new[1] <= old[1]:
        return False
    return any(
        moved > months_after(was, MOVE_MONTHS) or moved < months_after(was, -MOVE_MONTHS)
        for was, moved in zip(old, new, strict=True)
    )


def same_dates(live: LiveCatalyst, value: object) -> bool:
    """Say whether the claim gives the window the catalyst shows now: same start, end, and precision."""
    stated = claim_value(value)
    row = live.row
    return (row.window_start.isoformat(), row.window_end.isoformat(), row.window_precision.value) == (
        stated.get("window_start"),
        stated.get("window_end"),
        stated.get("window_precision"),
    )


@dataclass(frozen=True)
class Candidate:
    """What the check reads about one claim."""

    value: dict[str, Any]
    quote: str
    key: Key | None
    rank: Rank
    other_drugs: frozenset[str] = frozenset()  # every drug name on file but the claim's own, case-folded
    tied: bool = False  # another unpublished claim of the same rank gives this event other dates (O2)


def _fail(reason: str) -> CheckResult:
    return CheckResult(WRITER_CHECK, CheckOutcome.FAIL, reason)


def safe_to_write(candidate: Candidate, where: Place, today: date) -> CheckResult:
    """Decide whether the writer can place one claim without guessing (see the module text)."""
    if candidate.key is None:
        return _fail(NO_EVENT)
    if where.hold is not None:
        return _fail(where.hold)
    if candidate.tied:
        return _fail(TIED)
    live = where.catalyst
    if live is None:
        drug = candidate.value.get("drug")
        stated = drug if isinstance(drug, str) else None
        unclear = candidate.key.drugs and drug_role(candidate.quote, stated, candidate.other_drugs) is None
        return _fail(ROLE_UNCLEAR) if unclear else CheckResult(WRITER_CHECK, CheckOutcome.PASS)
    return _against_live(candidate, live, today)


def _against_live(candidate: Candidate, live: LiveCatalyst, today: date) -> CheckResult:
    """Decide a claim about a published catalyst: a sane date change from a better source, or nothing.

    Gives every failing reason, so lifting one never skips the others (Opus review of PR #84, B1).
    """
    window = window_of(candidate.value)
    if window is None or same_dates(live, candidate.value):  # `has_window` fails a missing one
        return CheckResult(WRITER_CHECK, CheckOutcome.PASS)
    # Among sources of equal rank the most recently published wins (spec: Which claim wins), so a
    # same-tier source of another day settles a window that does not overlap: the newer one moves
    # it, an older one loses and writes nothing (ADR 0069). Two of the same day still wait. Not
    # for an event with several dated steps: a newer date there may be another step, such as a
    # merger's stockholder vote rather than its close (Opus review of PR #164, B1).
    steps = candidate.key is not None and candidate.key.catalyst_type in SEVERAL_STEPS
    newest = newer_same_rank(candidate.rank, live.source) or newer_same_rank(live.source, candidate.rank)
    settled = newest and not steps
    reasons = [] if settled or overlap(window, live.window) else [NOT_OVERLAPPING]
    outranks = ranks_above(
        (candidate.rank.tier, candidate.rank.published_at), (live.source.tier, live.source.published_at)
    )
    if candidate.rank == live.source:  # neither outranks the other, so a person decides (O2)
        reasons.append(TIED)
    elif outranks:
        if window[1] < today <= live.window[1]:
            reasons.append(PASSED)
        if too_far(live.window, window):
            reasons.append(TOO_FAR)
        if live.key.catalyst_type == CatalystType.MERGER_ACQUISITION.value:
            # A vote, waiting period, tender expiry or record date never replaces the close on its
            # own (ADR 0083). The reason is listed beside any other, so a person approving a long
            # move sees the vote too (Opus re-review of PR #173 at ffd136d).
            date_text = candidate.value.get("date_text")
            step = deal_step_hold(candidate.quote, date_text if isinstance(date_text, str) else None)
            if step is not None:
                reasons.append(step)
    if not reasons:
        return CheckResult(WRITER_CHECK, CheckOutcome.PASS)
    moved = f"{_WINDOWS}{_span(live.window)} to {_span(window)})" if any(map(_may_approve, reasons)) else ""
    return _fail("; ".join(reasons) + moved)


def newer_same_rank(claim: Rank, other: Rank) -> bool:
    """Say whether a source has the other's tier and was published on a later New York day (ADR 0069)."""
    return claim.tier is other.tier and _day(claim.published_at) > _day(other.published_at)


def _day(at: datetime) -> date:
    return at.astimezone(NEW_YORK).date()


def _span(window: tuple[date, date]) -> str:
    return f"{window[0].isoformat()}..{window[1].isoformat()}"


@dataclass(frozen=True)
class Stated:
    """What one unpublished claim says about its event, as the tie check reads it."""

    claim_id: UUID
    key: Key
    rank: Rank
    window: tuple[object, object, object]  # start, end, and precision, as the claim stores them


def _same_event(a: Key, b: Key) -> bool:
    """Say whether two claims could state one event: as `place` matches, trials named or not."""
    same = (a.company_id, a.catalyst_type, a.drugs, a.indication) == (
        b.company_id,
        b.catalyst_type,
        b.drugs,
        b.indication,
    )
    return same and (a.trials == b.trials or not a.trials or not b.trials)


def tied_claims(stated: Iterable[Stated]) -> frozenset[UUID]:
    """Return every claim that another claim of the same rank states as the same event, with other dates.

    Without a window a claim ties with nothing: `has_window` holds it anyway.
    """
    groups: defaultdict[Rank, list[Stated]] = defaultdict(list)
    for item in stated:
        if all(item.window):
            groups[item.rank].append(item)
    tied: set[UUID] = set()
    for group in groups.values():
        for a, b in combinations(group, 2):
            if a.window != b.window and _same_event(a.key, b.key):
                tied |= {a.claim_id, b.claim_id}
    return frozenset(tied)


def load_ties(
    session: Session, matches: Mapping[UUID, Sequence[Match]], cited: Mapping[UUID, UUID]
) -> frozenset[UUID]:
    """Find the tied claims among those not yet published, from each document's latest reading.

    Only the current extractor prompt counts: the gate holds an older prompt's claims anyway, and
    a superseded reading must not hold the one that replaced it.
    """
    claim, document = TABLES[Claim], TABLES[SourceDocument]
    query = (
        select(
            claim.c.id,
            claim.c.value,
            claim.c.source_document_id,
            claim.c.extracted_at,
            document.c.source_tier,
            document.c.published_at,
        )
        .join(document, document.c.id == claim.c.source_document_id)
        .where(
            claim.c.agent == ROLE,
            claim.c.field.startswith("catalyst:"),
            claim.c.prompt_id == EXTRACTOR_PROMPT[0],
            claim.c.prompt_version == EXTRACTOR_PROMPT[1],
        )
    )
    rows = list(session.execute(query))
    latest: dict[UUID, datetime] = {}
    for row in rows:
        latest[row.source_document_id] = max(
            row.extracted_at, latest.get(row.source_document_id, row.extracted_at)
        )
    stated: list[Stated] = []
    for row in rows:
        key = claim_key(row.value, matches.get(row.id, []))
        if key is None or row.id in cited or row.extracted_at != latest[row.source_document_id]:
            continue
        value = claim_value(row.value)
        window = (value.get("window_start"), value.get("window_end"), value.get("window_precision"))
        stated.append(Stated(row.id, key, Rank(SourceTier(row.source_tier), row.published_at), window))
    return tied_claims(stated)


def drug_names(session: Session) -> dict[UUID, frozenset[str]]:
    """Return every drug's names on file, preferred and other, case-folded."""
    drug, name = TABLES[Drug], TABLES[DrugName]
    found: defaultdict[UUID, set[str]] = defaultdict(set)
    for row in session.execute(select(drug.c.id, drug.c.preferred_name)):
        found[row.id].add(row.preferred_name.casefold())
    for row in session.execute(select(name.c.drug_id, name.c.name)):
        found[row.drug_id].add(row.name.casefold())
    return {drug_id: frozenset(names) for drug_id, names in found.items()}


def others(names: dict[UUID, frozenset[str]], key: Key | None) -> frozenset[str]:
    """Return the names of every drug on file except the claim's own matched drugs."""
    own = key.drugs if key is not None else frozenset[UUID]()
    mine: set[str] = set()
    rest: set[str] = set()
    for drug_id, drug_names_ in names.items():
        (mine if drug_id in own else rest).update(drug_names_)
    return frozenset(rest - mine)


def safe_results(session: Session, today: date) -> dict[UUID, CheckResult]:
    """Compute, without storing, `safe_to_write` for every extractor claim against the published catalysts."""
    claim, document = TABLES[Claim], TABLES[SourceDocument]
    live, matches, names = load_live(session), load_matches(session), drug_names(session)
    ties = load_ties(session, matches, live.cited)
    query = (
        select(claim.c.id, claim.c.value, claim.c.quote, document.c.source_tier, document.c.published_at)
        .join(document, document.c.id == claim.c.source_document_id)
        .where(claim.c.agent == ROLE, claim.c.field.startswith("catalyst:"))
    )
    results: dict[UUID, CheckResult] = {}
    for row in session.execute(query):
        if row.id in live.cited:  # already written
            results[row.id] = CheckResult(WRITER_CHECK, CheckOutcome.PASS)
            continue
        key = claim_key(row.value, matches.get(row.id, []))
        rank = Rank(SourceTier(row.source_tier), row.published_at)
        candidate = Candidate(
            claim_value(row.value), row.quote, key, rank, others(names, key), row.id in ties
        )
        results[row.id] = safe_to_write(candidate, live.place(key), today)
    return results


@dataclass
class SafeReport:
    """What one run of the check found."""

    claims: int = 0
    outcomes: Counter[str] = field(default_factory=Counter[str])

    def summary(self) -> dict[str, Any]:
        """Return the counts as plain JSON."""
        return {"claims": self.claims, "outcomes": dict(self.outcomes)}


def check_safe_to_write(session_factory: sessionmaker[Session], now: Callable[[], datetime]) -> SafeReport:
    """Store `safe_to_write` for every extractor claim; safe to re-run.

    Every claim is checked; only outcomes that changed are written (ADR 0064).
    """
    report = SafeReport()
    at = now()
    with session_factory.begin() as session:
        found: list[Found] = []
        for claim_id, result in safe_results(session, at.astimezone(NEW_YORK).date()).items():
            found.append(Found(claim_id, result))
            report.claims += 1
            report.outcomes[f"{result.check}:{result.outcome.value}"] += 1
        write_checks(session, found, at, load_stamps(session, [WRITER_CHECK]))
    log_event(_log, "safe_to_write_checked", **report.summary())
    return report
