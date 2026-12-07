"""Events that already happened (ADR 0084): a later release of the company resolves the open entry.

The pre-publication reviews of the 30 November issue found about 25 published catalysts whose event
had already happened, all still listed as upcoming: topline or interim data already reported
(Viridian VRDN-008, Disc APOLLO, Monte Rosa GFORCE-1, Janux JANX011, Acumen ALTITUDE-AD),
enrollment completed (Coya ALSTARS), a submission done (Larimar's rolling BLA, Arrowhead's sNDA,
Kyverna's BLA, AEON's IND, Immunome's EU MAA validated) and a presentation given (Nkarta at ACR).
The company's own later release said so.

The pages in `PAGES` are shaped like those releases (not verbatim copies, and their dates are moved
to fit the test clock). Plain code finds the past-tense sentence; it only ever resolves, never
publishes or moves an entry, and does nothing when unsure.
"""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from catalyst import cli
from catalyst.api.access import Access
from catalyst.api.read import catalyst as read_catalyst
from catalyst.api.read import published
from catalyst.collectors.documents import FetchedDocument, store_fetched
from catalyst.db.tables import TABLES
from catalyst.outreach.digest import build_digest
from catalyst.publish.happened import (
    EVENT_RESOLVER,
    HAPPENED_EVENT,
    Event,
    event_marks,
    happened_sentences,
    held_by_happened,
    sentence_matches,
    study_names,
    venues,
)
from catalyst.publish.live import Key, LiveCatalyst, Rank
from catalyst.publish.write import publish_claims
from catalyst.schemas import (
    Catalyst,
    CatalystChange,
    Claim,
    ClaimCheck,
    Company,
    CompanyTicker,
    DocumentMatch,
    Drug,
    SourceTier,
    Trial,
    TrialPhase,
)
from catalyst.sealed import BEGIN, generate_keypair, unseal
from catalyst.snapshots import LocalSnapshotStore
from test_publish_writer import NOW, OCT_14, VERIFIER_MODEL, World

TOPLINE = "topline_readout"
ENROLLMENT = "enrollment_completion"
SUBMISSION = "regulatory_submission"
ACCEPTANCE = "regulatory_acceptance"
CONFERENCE = "conference_presentation"
H2 = "second half of 2026"
DAY = timedelta(days=1)
LATER = NOW + 40 * DAY  # 27 November 2026
SOURCE = OCT_14.date()  # the open entries' window source is published on 14 October 2026


def _release(*paragraphs: str, about: str = "") -> str:
    body = "".join(f"<p>{p}</p>\n" for p in paragraphs)
    tail = f"<p>About {about}</p>\n<p>{about} is a biotechnology company.</p>\n" if about else ""
    head = "<html><head><title>ex991.htm</title></head><body>\n<p>Exhibit 99.1</p>\n"
    return f"{head}{body}{tail}</body></html>\n"


# Pages shaped like the real releases, and the negative cases. They are not recorded copies (no live
# site is fetched from a session), so they live here, not in tests/fixtures, as in test_closed_deals.
PAGES: dict[str, str] = {
    "viridian-vrdn-008": _release(
        "<b>Viridian Therapeutics Reports Topline Data from Phase 1 Trial of VRDN-008</b>",
        "WALTHAM, Mass., Nov. 4, 2026 &#8211; Viridian Therapeutics, Inc. (Nasdaq: VRDN) today announced "
        "positive topline data from its Phase 1 trial of VRDN-008 in healthy volunteers.",
        "Viridian expects to begin a Phase 3 program of VRDN-008 in 2027.",
        about="Viridian",
    ),
    "disc-apollo": _release(
        "<b>Disc Medicine Announces Positive Topline Results from Phase 2 APOLLO Trial</b>",
        "WATERTOWN, Mass., Nov. 10, 2026 &#8211; Disc Medicine, Inc. (Nasdaq: IRON) today announced "
        "positive topline results from the Phase 2 APOLLO trial of bitopertin in erythropoietic "
        "protoporphyria.",
        about="Disc Medicine",
    ),
    "monte-rosa-gforce-1": _release(
        "Monte Rosa Therapeutics, Inc. (Nasdaq: GLUE) today reported interim data from the Phase 1 "
        "GFORCE-1 trial of MRT-8102.",
    ),
    "janux-janx011": _release(
        "Janux Therapeutics, Inc. (Nasdaq: JANX) today announced initial clinical data from the Phase 1 "
        "trial of JANX011.",
    ),
    "acumen-altitude-ad": _release(
        "Acumen Pharmaceuticals, Inc. (Nasdaq: ABOS) today announced topline results from the Phase 2 "
        "ALTITUDE-AD study of sabirnetug in early Alzheimer&#8217;s disease.",
    ),
    "coya-alstars": _release(
        "Coya Therapeutics, Inc. (Nasdaq: COYA) today announced that it has completed enrollment in the "
        "Phase 2 ALSTARS trial of COYA 302.",
    ),
    "larimar-bla": _release(
        "Larimar Therapeutics, Inc. (Nasdaq: LRMR) today announced that it has completed the rolling "
        "submission of its BLA to the FDA for nomlabofusp.",
    ),
    "arrowhead-snda": _release(
        "Arrowhead Pharmaceuticals, Inc. (Nasdaq: ARWR) today announced that it has submitted an sNDA to "
        "the FDA for plozasiran.",
    ),
    "kyverna-bla": _release(
        "Kyverna Therapeutics, Inc. (Nasdaq: KYTX) today announced it has completed its BLA submission to "
        "the FDA for KYV-101.",
    ),
    "aeon-ind": _release(
        "AEON Biopharma, Inc. (NYSE American: AEON) today announced that it submitted an IND to the FDA "
        "for ABP-450.",
    ),
    "immunome-maa": _release(
        "Immunome, Inc. (Nasdaq: IMNM) today announced that the European Medicines Agency (EMA) has "
        "validated its MAA for varegacestat.",
    ),
    "nkarta-acr": _release(
        "Nkarta, Inc. (Nasdaq: NKTX) today announced that clinical data for NKX019 in lupus nephritis "
        "were presented at ACR Convergence 2026.",
    ),
}


@pytest.fixture
def world(session_factory: sessionmaker[Session], tmp_path: Path) -> World:
    return World(session_factory, LocalSnapshotStore(tmp_path))


def _publish(world: World, at: datetime) -> dict[str, Any]:
    return publish_claims(world.factory, world.store, lambda: at, verifier_model=VERIFIER_MODEL).summary()


def _retitle(world: World, claim: UUID, title: str) -> None:
    table = TABLES[Claim]
    with world.factory.begin() as session:
        value = session.execute(select(table.c.value).where(table.c.id == claim)).scalar_one()
        session.execute(update(table).where(table.c.id == claim).values(value=value | {"title": title}))


_ciks = iter(range(500, 10_000))
_ncts = iter(range(10_000_000, 99_999_999))


def _company(world: World, name: str, ticker: str) -> UUID:
    world.company = world.add(Company(cik=next(_ciks), name=name, sic_code="2834"))
    world.add(
        CompanyTicker(company_id=world.company, ticker=ticker, exchange="Nasdaq", valid_from=date(2020, 1, 1))
    )
    return world.company


def _claim(
    world: World,
    sentence: str,
    *,
    drug: str | None,
    catalyst_type: str,
    title: str,
    drug_id: UUID | None = None,
    trial: UUID | None = None,
    date_text: str = H2,
    published: datetime = OCT_14,
    indication: str | None = None,
) -> UUID:
    if drug and drug_id is None:
        drug_id = world.add(Drug(company_id=world.company, preferred_name=drug))
    claim = world.claim(
        date_text,
        published=published,
        sentence=sentence,
        drug=drug,
        drug_id=drug_id,
        trial=trial or False,
        catalyst_type=catalyst_type,
        indication=indication,
    )
    _retitle(world, claim, title)  # the extractor's own title, kept in the claim, never published
    return claim


def _trial(world: World, study: str, phase: TrialPhase = TrialPhase.PHASE_2) -> UUID:
    return world.add(Trial(nct_id=f"NCT{next(_ncts):08d}", study_name=study, phase=phase))


def _open(world: World, sentence: str, **kind: Any) -> UUID:
    """Publish one entry from a release of 14 October; return its id."""
    _claim(world, sentence, **kind)
    assert _publish(world, NOW)["catalysts_created"] == 1, "the gate must publish the open entry"
    (row,) = [r for r in world.rows(Catalyst) if r.company_id == world.company]
    assert row.status == "upcoming"
    return row.id


def _document(world: World, page: str, published: datetime, *, company: UUID | None = None) -> UUID:
    content = PAGES.get(page, page).encode()
    key = f"sec:{abs(hash((page, published)))}"
    document, _ = store_fetched(
        FetchedDocument(
            source_key=key,
            url=f"https://www.sec.gov/Archives/edgar/data/9/{abs(hash(key))}.htm",
            publisher="SEC EDGAR",
            source_tier=SourceTier.REGULATOR_OR_SEC,
            document_type="8-K EX-99.1",
            published_at=published,
            content=content,
            content_type="text/html",
        ),
        world.store,
        world.factory,
        (company or world.company, DocumentMatch.SEC_CIK),
        lambda: published,
    )
    return document.id


def _status(world: World, catalyst_id: UUID) -> str:
    (row,) = [r for r in world.rows(Catalyst) if r.id == catalyst_id]
    return row.status


def _page(*paragraphs: str) -> str:
    return "<html><body>" + "".join(f"<p>{p}</p>" for p in paragraphs) + "</body></html>"


# --- The past-tense sentence, read by plain code ---


@pytest.mark.parametrize(
    ("sentence", "kind"),
    [
        (
            "Disc Medicine, Inc. today announced positive topline results from the Phase 2 APOLLO trial.",
            TOPLINE,
        ),
        ("Viridian has reported topline data from its Phase 1 trial of VRDN-008.", TOPLINE),
        ("Topline results from the APOLLO trial of bitopertin were announced on November 3, 2026.", TOPLINE),
        ("The Phase 2 APOLLO trial of bitopertin met its primary endpoint.", TOPLINE),
        ("Monte Rosa today reported interim data from the GFORCE-1 trial of MRT-8102.", TOPLINE),
        (
            "Coya today announced that it has completed enrollment in the ALSTARS trial of COYA 302.",
            ENROLLMENT,
        ),
        ("Enrollment in the ALSTARS trial of COYA 302 is complete.", ENROLLMENT),
        ("The last patient was enrolled in the ALSTARS trial of COYA 302.", ENROLLMENT),
        ("The ALSTARS trial of COYA 302 is fully enrolled.", ENROLLMENT),
        ("Larimar has completed the rolling submission of its BLA for nomlabofusp.", SUBMISSION),
        ("Arrowhead submitted an sNDA to the FDA for plozasiran.", SUBMISSION),
        ("An IND for ABP-450 was submitted to the FDA.", SUBMISSION),
        ("Kyverna submitted a Biologics License Application for KYV-101.", SUBMISSION),
        ("The EMA has validated the MAA for varegacestat.", SUBMISSION),  # validated: it was submitted
        ("The EMA has validated the MAA for varegacestat.", ACCEPTANCE),
        ("The FDA accepted the BLA for KYV-101 for filing.", ACCEPTANCE),
        ("The BLA for KYV-101 has been accepted for priority review.", ACCEPTANCE),
        ("Data for NKX019 were presented at ACR Convergence 2026.", CONFERENCE),
        ("Nkarta presented new data for NKX019 at ACR Convergence 2026.", CONFERENCE),
        ("A poster on NKX019 was presented at ACR Convergence 2026.", CONFERENCE),
    ],
)
def test_a_sentence_saying_the_event_happened_counts(sentence: str, kind: str) -> None:
    assert [s.sentence for s in happened_sentences(sentence, kind)] == [sentence]


@pytest.mark.parametrize(
    ("sentence", "kind"),
    [
        ("Disc expects to announce topline results from the Phase 2 APOLLO trial of bitopertin.", TOPLINE),
        ("Disc plans to report topline results from the APOLLO trial.", TOPLINE),
        ("Disc is on track to report topline data from APOLLO in December 2026.", TOPLINE),
        ("Disc will report topline results from APOLLO.", TOPLINE),
        ("Disc anticipates having reported topline data from APOLLO by year-end.", TOPLINE),
        ("If the APOLLO trial met its primary endpoint, Disc would file an NDA.", TOPLINE),
        ("As previously reported, Disc announced topline results from APOLLO.", TOPLINE),
        ("Disc has not reported topline results from APOLLO.", TOPLINE),
        ("Disc reported third quarter 2026 financial results.", TOPLINE),
        ("Viridian reported preclinical data for VRDN-008.", TOPLINE),
        ("Topline data from APOLLO are expected in the fourth quarter of 2026.", TOPLINE),
        ("Disc Medicine Announces Positive Topline Results from APOLLO", TOPLINE),  # present tense
        ("Following the topline results announced in June, Disc reported data from APOLLO.", TOPLINE),
        ("Coya completed enrollment in the ALSTARS trial.", TOPLINE),  # another kind of event
        ("Coya expects to complete enrollment in ALSTARS by year-end.", ENROLLMENT),
        ("Enrollment in ALSTARS is expected to be completed in December 2026.", ENROLLMENT),
        ("Coya has not yet completed enrollment in ALSTARS.", ENROLLMENT),
        ("Coya completed enrollment in ALSTARS, subject to screening of the last patients.", ENROLLMENT),
        ("Larimar submitted the first module of its rolling BLA for nomlabofusp.", SUBMISSION),
        ("Larimar initiated the rolling submission of its BLA.", SUBMISSION),
        ("Larimar submitted a rolling BLA for nomlabofusp.", SUBMISSION),  # rolling: only its completion
        ("Arrowhead filed a patent application for plozasiran.", SUBMISSION),
        ("Arrowhead filed a Form 8-K.", SUBMISSION),
        ("Arrowhead submitted an sNDA to the FDA for plozasiran.", ACCEPTANCE),  # submitted, not accepted
        ("The FDA is expected to accept the BLA for filing.", ACCEPTANCE),
        ("An abstract on NKX019 was accepted for presentation at ACR Convergence 2026.", CONFERENCE),
        ("Data for NKX019 will be presented at ACR Convergence 2026.", CONFERENCE),
        ("Data for NKX019 are to be presented at ACR Convergence 2026.", CONFERENCE),
        ("Nkarta presented at the Jefferies Healthcare Conference.", ENROLLMENT),
        ("Disc Medicine announced topline results from APOLLO.", "merger_acquisition"),  # not a type here
    ],
)
def test_a_plan_a_condition_history_or_another_kind_does_not_count(sentence: str, kind: str) -> None:
    assert happened_sentences(sentence, kind) == []


def test_sentences_are_cut_at_their_ends_and_placed_in_their_text() -> None:
    text = "Disc Inc. (Nasdaq: IRON) has reported topline data from APOLLO. Disc will host a call."
    (found,) = happened_sentences(text, TOPLINE)
    assert found.sentence == "Disc Inc. (Nasdaq: IRON) has reported topline data from APOLLO."
    assert text[found.start : found.end] == found.sentence


def test_marks_read_phase_stage_region_part_and_application() -> None:
    assert event_marks("topline data from Part B of the Phase 1 trial") == {
        "phase:1",
        "stage:topline",
        "part:b",
    }
    assert event_marks("submitted a Biologics License Application") == {"app:bla", "region:us"}
    assert event_marks("the EMA has validated its MAA") == {"app:maa", "region:eu"}
    assert event_marks("submitted an sNDA") == {"app:snda", "region:us"}
    assert event_marks("submitted an IND for ABP-450") == {"app:ind"}
    assert event_marks("interim data from Cohort 2") == {"stage:interim", "cohort:2"}


def test_study_names_are_the_named_trials_not_regulators_or_drugs() -> None:
    assert study_names("topline results from the Phase 2 APOLLO trial of bitopertin") == {"apollo"}
    assert study_names("the Phase 1 GFORCE-1 trial of MRT-8102") == {"gforce1"}
    assert study_names("the ALTITUDE-AD study of sabirnetug") == {"altitudead"}
    assert study_names("submitted an sNDA to the FDA for plozasiran") == set()
    assert study_names("topline data from its Phase 1 trial of VRDN-008") == set()


def test_venues_are_the_named_meetings() -> None:
    assert venues("were presented at ACR Convergence 2026.") == {"acr convergence"}
    assert venues("at the EULAR 2026 Congress in Barcelona") == {"eular congress"}
    assert venues("reported data at Week 24 from APOLLO") == set()


# --- The whole test of a sentence against an open entry ---


def _event(kind: str = TOPLINE, drug: str = "bitopertin", **facts: Any) -> Event:
    return Event(
        catalyst_type=kind,
        drug=drug,
        studies=frozenset(facts.get("studies", {"apollo"})),
        marks=frozenset(facts.get("marks", {"phase:2", "stage:topline"})),
        venues=frozenset(facts.get("venues", set())),
        source=facts.get("source", SOURCE),
        indication=facts.get("indication", ""),
        indication_matched=facts.get("indication_matched", ""),
        known_indications=frozenset(facts.get("known_indications", set())),
    )


APOLLO = "Disc today announced positive topline results from the Phase 2 APOLLO trial of bitopertin."


def test_the_same_drug_trial_phase_and_stage_match() -> None:
    assert sentence_matches(_event(), APOLLO)


@pytest.mark.parametrize(
    ("event", "sentence"),
    [
        (_event(), APOLLO.replace("APOLLO", "AURORA")),  # another trial
        (_event(), APOLLO.replace("Phase 2", "Phase 1b")),  # another phase
        (_event(), APOLLO.replace("topline", "interim")),  # another stage
        (_event(), APOLLO.replace(" topline", "")),  # the stage is not stated: unsure
        (_event(), APOLLO.replace("bitopertin", "DISC-0974")),  # another drug
        (_event(), APOLLO.replace("bitopertin", "bitopertin in combination with luspatercept")),
        (_event(), APOLLO.replace("the Phase 2 APOLLO trial", "a Phase 2 trial")),  # no trial named
        (_event(studies=set()), APOLLO),  # the entry names no trial, the sentence does
        (_event(drug=""), APOLLO),  # an entry without a drug is never resolved
        (_event(), APOLLO.replace("today", "in June 2026")),  # dated before the entry's own source
        (_event(), APOLLO.replace("today", "in 2025")),
        (_event(), APOLLO.replace("APOLLO trial", "APOLLO and AURORA trials")),  # another trial too
        (
            _event(marks={"phase:1", "stage:topline", "part:b"}, studies=set(), drug="VRDN-008"),
            "Viridian reported positive topline data from Part A of the Phase 1 trial of VRDN-008.",
        ),
        (
            _event(marks={"phase:1", "stage:topline"}, studies=set(), drug="VRDN-008"),
            "Viridian reported positive topline data from Part A of the Phase 1 trial of VRDN-008.",
        ),
        (
            _event(SUBMISSION, "ABP-450", marks={"app:ind"}, studies=set()),
            "AEON submitted an NDA for ABP-450.",  # another application
        ),
        (
            _event(SUBMISSION, "varegacestat", marks={"app:maa", "region:eu"}, studies=set()),
            "Immunome submitted a BLA for varegacestat.",
        ),
        (
            _event(CONFERENCE, "NKX019", marks=set(), studies=set(), venues={"acr convergence"}),
            "Data for NKX019 were presented at the EULAR 2026 Congress.",  # another meeting
        ),
        (
            _event(CONFERENCE, "NKX019", marks=set(), studies=set(), venues=set()),
            "Data for NKX019 were presented at ACR Convergence 2026.",  # the entry names no meeting
        ),
        (
            _event(ENROLLMENT, "COYA 302", marks={"phase:2"}, studies={"alstars"}),
            "Coya completed enrollment in the Phase 2 ALSTARS trial of COYA 3021.",  # not the drug's name
        ),
    ],
)
def test_another_event_of_the_same_drug_or_an_unsure_one_does_not_match(event: Event, sentence: str) -> None:
    assert not sentence_matches(event, sentence)


@pytest.mark.parametrize(
    ("event", "sentence"),
    [
        (  # a drug given with its other name in brackets
            _event(drug="veligrotug (VRDN-001)", studies=set(), marks={"phase:3", "stage:topline"}),
            "Viridian reported positive topline data from the Phase 3 trial of VRDN-001.",
        ),
        (  # no region in the entry: the sentence's regulator does not matter
            _event(SUBMISSION, "ABP-450", marks={"app:ind"}, studies=set()),
            "AEON submitted an IND to the FDA for ABP-450.",
        ),
        (
            _event(CONFERENCE, "NKX019", marks=set(), studies=set(), venues={"acr convergence"}),
            "Data for NKX019 in lupus nephritis were presented at ACR Convergence 2026.",
        ),
        (
            _event(ENROLLMENT, "COYA 302", marks={"phase:2"}, studies={"alstars"}),
            "Coya completed enrollment in the Phase 2 ALSTARS trial of COYA 302.",
        ),
    ],
)
def test_the_same_event_matches(event: Event, sentence: str) -> None:
    assert sentence_matches(event, sentence)


# --- Opus review of PR #200 at b9df5f2 ---

VRDN: dict[str, Any] = {"drug": "VRDN-008", "studies": set[str](), "marks": {"phase:1", "stage:topline"}}
MG = "Viridian today reported topline data from the Phase 1 trial of VRDN-008 in myasthenia gravis."
TED = "Viridian today reported topline data from the Phase 1 trial of VRDN-008 in thyroid eye disease."


@pytest.mark.parametrize(
    "event",
    [
        _event(**VRDN, indication="thyroid eye disease"),  # as written
        _event(**VRDN, indication_matched="thyroid eye disease"),  # as matched
        _event(  # a known indication named anywhere in the sentence
            **VRDN,
            indication="thyroid eye disease",
            known_indications={"thyroid eye disease", "myasthenia gravis"},
        ),
    ],
)
def test_finding_1_a_sentence_naming_another_indication_does_not_match(event: Event) -> None:
    assert not sentence_matches(event, MG)
    assert sentence_matches(event, TED)


def test_finding_1_an_indication_in_brackets_or_after_patients_with_agrees() -> None:
    event = _event(**VRDN, indication="TED")
    assert sentence_matches(event, TED.replace("thyroid eye disease", "thyroid eye disease (TED)"))
    assert sentence_matches(
        _event(**VRDN, indication="thyroid eye disease"),
        TED.replace("in thyroid eye disease", "in patients with thyroid eye disease"),
    )
    assert sentence_matches(_event(**VRDN), MG)  # the entry states none: one side none (ADR 0082)
    assert sentence_matches(
        _event(**VRDN, indication="thyroid eye disease"), TED.replace(" in thyroid eye disease", "")
    )


ZX: dict[str, Any] = {"drug": "ZX-101", "studies": set[str](), "marks": {"phase:1", "stage:topline"}}


@pytest.mark.parametrize(
    ("event", "sentence"),
    [
        (
            _event(**VRDN),
            "Viridian today reported topline data from the Phase 1 trial of VRDN-008 and pembrolizumab.",
        ),
        (
            _event(**ZX),
            "Zenith today reported topline data from the Phase 1 trial of ZX-101 administered in combination "
            "with pembrolizumab.",
        ),
        (
            _event(**ZX),
            "Zenith today reported topline data from the Phase 1 trial of ZX-101 dosed with pembrolizumab.",
        ),
        (
            _event(**ZX),
            "Zenith today reported topline data from the Phase 1 trial of ZX-101 given with Keytruda.",
        ),
        (
            _event(**ZX),
            "Zenith today reported topline data from the Phase 1 trial of ZX-101 plus chemotherapy.",
        ),
    ],
)
def test_finding_2_a_joining_word_anywhere_refuses_a_single_drug_entry(event: Event, sentence: str) -> None:
    assert not sentence_matches(event, sentence)


def test_finding_2_a_combination_entry_and_patients_with_still_match() -> None:
    combination = _event(**(ZX | {"drug": "ZX-101 in combination with pembrolizumab"}))
    assert sentence_matches(
        combination,
        "Zenith today reported topline data from the Phase 1 trial of ZX-101 in combination with "
        "pembrolizumab.",
    )
    assert sentence_matches(
        _event(**VRDN),
        "Viridian today reported topline data from the Phase 1 trial of VRDN-008 in patients with TED.",
    )


def test_finding_3_time_points_and_parts_of_a_study_are_marks() -> None:
    assert event_marks("reported positive 12-week data") == {"time:12w"}
    assert event_marks("52-week topline data") == {"time:52w", "stage:topline"}
    assert event_marks("data at Week 24 and Month 12") == {"time:24w", "time:12m"}
    assert event_marks("initial data from the first cohort of patients") == {"subset:initial", "subset:first"}
    assert event_marks("the first 20 patients") == {"subset:first"}
    assert event_marks("the dose-escalation portion") == {"subset:dose-escalation", "subset:portion"}
    assert event_marks("the dose-expansion cohort of the open-label extension") == {
        "subset:dose-expansion",
        "subset:extension",
    }
    assert event_marks("the low-dose arm of the Japanese sub-study") == {
        "subset:arm",
        "subset:sub-study",
        "region:jp",
    }
    assert event_marks("preliminary results") == {"subset:preliminary"}


def test_finding_3_a_52_week_entry_is_not_resolved_by_12_week_data() -> None:
    event = _event(marks={"phase:2", "time:52w"})
    assert not sentence_matches(
        event, "Disc reported positive 12-week data from the Phase 2 APOLLO trial of bitopertin."
    )
    assert sentence_matches(
        event, "Disc reported positive 52-week data from the Phase 2 APOLLO trial of bitopertin."
    )


@pytest.mark.parametrize(
    "part",
    [
        "data from the first cohort of patients in",
        "initial data from",
        "data from the first 20 patients in",
        "data from the dose-escalation portion of",
        "data from the open-label extension of",
        "data from the low-dose arm of",
        "data from the Japanese sub-study of",
    ],
)
def test_finding_3_a_part_of_the_study_does_not_resolve_an_entry_without_one(part: str) -> None:
    event = _event(marks={"phase:2"})
    assert sentence_matches(event, "Disc reported data from the Phase 2 APOLLO trial of bitopertin.")
    assert not sentence_matches(event, f"Disc reported {part} the Phase 2 APOLLO trial of bitopertin.")


@pytest.mark.parametrize(
    ("sentence", "kind"),
    [
        ("Arrowhead submitted an application for Orphan Drug Designation for plozasiran.", SUBMISSION),
        (
            "Arrowhead submitted an application for Breakthrough Therapy designation for plozasiran.",
            SUBMISSION,
        ),
        ("Arrowhead has submitted its request for Breakthrough Therapy designation to the FDA.", SUBMISSION),
        ("The FDA accepted the application for Breakthrough Therapy designation for plozasiran.", ACCEPTANCE),
        ("Nkarta presented a trial-in-progress poster for NKX019 at ACR Convergence 2026.", CONFERENCE),
    ],
)
def test_nits_a_designation_or_a_trial_in_progress_poster_does_not_count(sentence: str, kind: str) -> None:
    assert happened_sentences(sentence, kind) == []


def test_finding_1_on_the_database_another_indication_resolves_nothing(world: World) -> None:
    _company(world, "Viridian Therapeutics, Inc.", "VRDN")
    catalyst = _open(
        world,
        f"Topline data from the Phase 1 trial of VRDN-008 in thyroid eye disease are expected in the {H2}.",
        drug="VRDN-008",
        catalyst_type=TOPLINE,
        title="Phase 1 topline data for VRDN-008 in thyroid eye disease",
        indication="thyroid eye disease",
    )
    _document(world, _page(MG), NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"
    _document(world, _page(TED), NOW + 20 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 1
    assert _status(world, catalyst) == "resolved"


# --- Property tests ---

_PAST = [
    "Disc announced positive topline results from the Phase 2 APOLLO trial of bitopertin",
    "Disc reported topline data from the Phase 2 APOLLO trial of bitopertin",
    "Topline results from the Phase 2 APOLLO trial of bitopertin were announced",
]
_FUTURE = [
    "expects to",
    "plans to",
    "will",
    "is on track to",
    "intends to",
    "anticipates that it",
    "may",
    "aims to",
    "could",
    "would",
]


@given(st.sampled_from(_PAST), st.sampled_from(_FUTURE), st.sampled_from(["present", "report", "share"]))
def test_future_or_conditional_wording_anywhere_never_counts(past: str, future: str, verb: str) -> None:
    assert sentence_matches(_event(), f"{past}.")
    assert not sentence_matches(_event(), f"{past}, and Disc {future} {verb} more data in 2027.")
    assert not sentence_matches(_event(), f"Disc {future} confirm that {past[0].lower()}{past[1:]}.")


_STUDY = st.from_regex(r"[A-Z]{4,8}-[1-9]", fullmatch=True)  # study names like GFORCE-1, never a word


@given(_STUDY, _STUDY, st.sampled_from(["trial", "study"]))
def test_a_sentence_matches_only_the_entry_s_own_trial(mine: str, other: str, word: str) -> None:
    assume(mine != other)
    event = _event(studies={mine.replace("-", "").casefold()})
    sentence = f"Disc announced positive topline results from the Phase 2 {{}} {word} of bitopertin."
    assert sentence_matches(event, sentence.format(mine))
    assert not sentence_matches(event, sentence.format(other))


# --- The real cases, on the database ---


def _viridian(world: World) -> UUID:
    _company(world, "Viridian Therapeutics, Inc.", "VRDN")
    return _open(
        world,
        f"Topline data from the Phase 1 trial of VRDN-008 in healthy volunteers are expected in the {H2}.",
        drug="VRDN-008",
        catalyst_type=TOPLINE,
        title="Phase 1 topline data for VRDN-008",
    )


def _disc(world: World) -> UUID:
    _company(world, "Disc Medicine, Inc.", "IRON")
    return _open(
        world,
        f"Topline results from the Phase 2 APOLLO trial of bitopertin are expected in the {H2}.",
        drug="bitopertin",
        trial=_trial(world, "APOLLO"),
        catalyst_type=TOPLINE,
        title="Phase 2 APOLLO topline results for bitopertin",
    )


def _coya(world: World) -> UUID:
    _company(world, "Coya Therapeutics, Inc.", "COYA")
    return _open(
        world,
        f"Coya expects to complete enrollment in the Phase 2 ALSTARS trial of COYA 302 in the {H2}.",
        drug="COYA 302",
        trial=_trial(world, "ALSTARS"),
        catalyst_type=ENROLLMENT,
        title="Phase 2 ALSTARS enrollment completion for COYA 302",
    )


def _nkarta(world: World) -> UUID:
    _company(world, "Nkarta, Inc.", "NKTX")
    return _open(
        world,
        "Nkarta will present clinical data for NKX019 in lupus nephritis at ACR Convergence 2026 in "
        "October 2026.",
        drug="NKX019",
        catalyst_type=CONFERENCE,
        title="NKX019 data at ACR Convergence 2026",
        date_text="October 2026",
    )


CASES: dict[str, dict[str, Any]] = {
    "monte-rosa-gforce-1": {
        "company": ("Monte Rosa Therapeutics, Inc.", "GLUE"),
        "sentence": f"Interim data from the Phase 1 GFORCE-1 trial of MRT-8102 are expected in the {H2}.",
        "drug": "MRT-8102",
        "trial": ("GFORCE-1", TrialPhase.PHASE_1),
        "catalyst_type": TOPLINE,
        "title": "Phase 1 GFORCE-1 interim data for MRT-8102",
        "kind": "interim_data",
    },
    "janux-janx011": {
        "company": ("Janux Therapeutics, Inc.", "JANX"),
        "sentence": f"Initial clinical data from the Phase 1 trial of JANX011 are expected in the {H2}.",
        "drug": "JANX011",
        "catalyst_type": TOPLINE,
        "title": "Phase 1 initial clinical data for JANX011",
        "kind": TOPLINE,
    },
    "acumen-altitude-ad": {
        "company": ("Acumen Pharmaceuticals, Inc.", "ABOS"),
        "sentence": f"Topline results from the Phase 2 ALTITUDE-AD study of sabirnetug are expected in {H2}.",
        "drug": "sabirnetug",
        "trial": ("ALTITUDE-AD", TrialPhase.PHASE_2),
        "catalyst_type": TOPLINE,
        "title": "Phase 2 ALTITUDE-AD topline results for sabirnetug",
        "kind": TOPLINE,
    },
    "larimar-bla": {
        "company": ("Larimar Therapeutics, Inc.", "LRMR"),
        "sentence": f"Larimar plans to complete the rolling BLA submission for nomlabofusp in the {H2}.",
        "drug": "nomlabofusp",
        "catalyst_type": SUBMISSION,
        "title": "Rolling BLA submission for nomlabofusp",
        "kind": SUBMISSION,
    },
    "arrowhead-snda": {
        "company": ("Arrowhead Pharmaceuticals, Inc.", "ARWR"),
        "sentence": f"Arrowhead expects to submit an sNDA to the FDA for plozasiran in the {H2}.",
        "drug": "plozasiran",
        "catalyst_type": SUBMISSION,
        "title": "sNDA submission for plozasiran",
        "kind": SUBMISSION,
    },
    "kyverna-bla": {
        "company": ("Kyverna Therapeutics, Inc.", "KYTX"),
        "sentence": f"Kyverna expects to complete its BLA submission for KYV-101 in the {H2}.",
        "drug": "KYV-101",
        "catalyst_type": SUBMISSION,
        "title": "BLA submission for KYV-101",
        "kind": SUBMISSION,
    },
    "aeon-ind": {
        "company": ("AEON Biopharma, Inc.", "AEON"),
        "sentence": f"AEON plans to submit an IND for ABP-450 in the {H2}.",
        "drug": "ABP-450",
        "catalyst_type": SUBMISSION,
        "title": "IND submission for ABP-450",
        "kind": SUBMISSION,
    },
    "immunome-maa": {
        "company": ("Immunome, Inc.", "IMNM"),
        "sentence": f"Immunome expects the EMA to validate its MAA for varegacestat in the {H2}.",
        "drug": "varegacestat",
        "catalyst_type": ACCEPTANCE,
        "title": "EMA validation of the MAA for varegacestat",
        "kind": ACCEPTANCE,
    },
}


def _case(world: World, name: str) -> UUID:
    case = CASES[name]
    _company(world, *case["company"])
    trial = _trial(world, *case["trial"]) if "trial" in case else None
    return _open(
        world,
        case["sentence"],
        drug=case["drug"],
        trial=trial,
        catalyst_type=case["catalyst_type"],
        title=case["title"],
    )


def _resolving_claim(world: World, catalyst_id: UUID) -> Any:
    changes = world.rows(CatalystChange)
    (change,) = [c for c in changes if c.catalyst_id == catalyst_id and c.field == "status" and c.old_value]
    assert (change.old_value, change.new_value, change.is_correction) == ("upcoming", "resolved", False)
    (claim,) = [c for c in world.rows(Claim) if c.id == change.claim_id]
    return claim


def test_viridian_topline_data_resolve_the_entry_with_the_sentence_as_its_source(world: World) -> None:
    catalyst = _viridian(world)
    document = _document(world, "viridian-vrdn-008", NOW + 17 * DAY)
    summary = _publish(world, LATER)
    assert (summary["events_resolved"], summary["catalysts_created"], summary["catalysts_updated"]) == (
        1,
        0,
        0,
    )
    assert _status(world, catalyst) == "resolved"
    claim = _resolving_claim(world, catalyst)
    assert (claim.agent, claim.source_document_id, claim.subject_id) == (EVENT_RESOLVER, document, catalyst)
    assert claim.quote.startswith("WALTHAM, Mass., Nov. 4, 2026")
    assert claim.quote.endswith(
        "positive topline data from its Phase 1 trial of VRDN-008 in healthy volunteers."
    )
    assert (claim.provider, claim.model, claim.field) == ("plain code", "plain code", f"happened:{catalyst}")
    assert claim.value["kind"] == TOPLINE
    with world.factory() as session:  # the read shows the resolution with its source and quote
        shown = read_catalyst(session, catalyst, Access.PAID)
    assert shown is not None
    assert shown.catalyst.status == "resolved"
    (source,) = [s for s in shown.catalyst.sources if "status" in s.fields]
    assert (source.quote, source.claim_id) == (claim.quote, claim.id)


def test_disc_apollo_topline_results_resolve_the_entry(world: World) -> None:
    catalyst = _disc(world)
    _document(world, "disc-apollo", NOW + 23 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 1
    assert _status(world, catalyst) == "resolved"
    assert "topline results from the Phase 2 APOLLO trial" in _resolving_claim(world, catalyst).quote


def test_coya_completed_enrollment_resolves_the_entry(world: World) -> None:
    catalyst = _coya(world)
    _document(world, "coya-alstars", NOW + 10 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 1
    assert _status(world, catalyst) == "resolved"
    assert _resolving_claim(world, catalyst).value["kind"] == ENROLLMENT


def test_nkarta_presentation_at_acr_resolves_the_entry(world: World) -> None:
    catalyst = _nkarta(world)
    _document(world, "nkarta-acr", NOW + 9 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 1
    assert _status(world, catalyst) == "resolved"
    assert _resolving_claim(world, catalyst).value["venues"] == ["acr convergence"]


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_real_case_resolves_its_entry(world: World, name: str) -> None:
    catalyst = _case(world, name)
    _document(world, name, NOW + 20 * DAY)
    summary = _publish(world, LATER)
    assert (summary["events_resolved"], summary["catalysts_created"]) == (1, 0)
    assert _status(world, catalyst) == "resolved"
    assert _resolving_claim(world, catalyst).value["kind"] == CASES[name]["kind"]


def test_a_resolved_event_leaves_every_section_of_the_issue(world: World) -> None:
    _disc(world)
    monday = date(2026, 11, 30)
    with world.factory() as session:
        before = build_digest(published(session), monday, access=Access.PAID)
    assert len(before.upcoming) == 1
    _document(world, "disc-apollo", NOW + 23 * DAY)
    _publish(world, LATER)
    with world.factory() as session:
        after = build_digest(published(session), monday, access=Access.PAID)
    assert (after.moved, after.new, after.upcoming) == ([], [], [])


# --- When unsure, nothing happens ---


@pytest.mark.parametrize(
    "paragraphs",
    [
        ("Disc expects to announce topline results from the Phase 2 APOLLO trial of bitopertin this year.",),
        ("Disc remains on track to report topline results from the Phase 2 APOLLO trial of bitopertin.",),
        ("Disc today announced positive topline results from the Phase 2 AURORA trial of bitopertin.",),
        ("Disc today announced positive topline results from the Phase 1b APOLLO trial of bitopertin.",),
        ("Disc today announced positive interim results from the Phase 2 APOLLO trial of bitopertin.",),
        ("Disc today announced positive topline results from the Phase 2 APOLLO trial of DISC-0974.",),
        (
            "As previously reported, Disc announced topline results from the Phase 2 APOLLO trial of "
            "bitopertin.",
        ),
        ("In June 2026, Disc announced topline results from the Phase 2 APOLLO trial of bitopertin.",),
        ("Disc reported preclinical data for bitopertin at the APOLLO meeting.",),
        (
            "Disc reports quarterly results.",
            "About Disc Medicine",
            "Disc announced positive topline results from the Phase 2 APOLLO trial of bitopertin.",
        ),
        (
            "Disc today announced positive topline results from the Phase 2 APOLLO trial of bitopertin in "
            "combination with luspatercept.",
        ),
    ],
)
def test_a_plan_or_another_event_of_the_drug_resolves_nothing(
    world: World, paragraphs: tuple[str, ...]
) -> None:
    catalyst = _disc(world)
    _document(world, _page(*paragraphs), NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_part_a_data_do_not_resolve_a_part_b_entry(world: World) -> None:
    _company(world, "Viridian Therapeutics, Inc.", "VRDN")
    catalyst = _open(
        world,
        f"Topline data from Part B of the Phase 1 trial of VRDN-008 are expected in the {H2}.",
        drug="VRDN-008",
        catalyst_type=TOPLINE,
        title="Part B Phase 1 topline data for VRDN-008",
    )
    part_a = "Viridian today announced positive topline data from Part A of the Phase 1 trial of VRDN-008."
    _document(world, _page(part_a), NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_a_hidden_sentence_resolves_nothing(world: World) -> None:
    catalyst = _disc(world)
    hidden = (
        "<html><body><p>Exhibit 99.1</p><p style='display:none'>Disc today announced positive topline"
        " results from the Phase 2 APOLLO trial of bitopertin.</p><p>Disc reports results.</p></body></html>"
    )
    _document(world, hidden, NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_a_release_dated_before_the_entry_s_source_resolves_nothing(world: World) -> None:
    catalyst = _disc(world)
    _document(world, "disc-apollo", OCT_14 - DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_another_company_s_release_resolves_nothing(world: World) -> None:
    catalyst = _disc(world)
    other = world.add(Company(cik=99_999, name="Other Bio, Inc.", sic_code="2834"))
    _document(world, "disc-apollo", NOW + 19 * DAY, company=other)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_an_entry_of_another_kind_is_not_resolved_by_this_sentence(world: World) -> None:
    catalyst = _coya(world)  # enrollment completion
    data = "Coya today announced positive topline results from the Phase 2 ALSTARS trial of COYA 302."
    _document(world, _page(data), NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_a_submission_is_not_an_acceptance(world: World) -> None:
    catalyst = _case(world, "immunome-maa")  # regulatory acceptance
    _document(
        world,
        _page("Immunome today announced that it has submitted its MAA to the EMA for varegacestat."),
        NOW + 19 * DAY,
    )
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_an_ind_does_not_resolve_an_nda_entry(world: World) -> None:
    _company(world, "AEON Biopharma, Inc.", "AEON")
    catalyst = _open(
        world,
        f"AEON plans to submit an NDA for ABP-450 in the {H2}.",
        drug="ABP-450",
        catalyst_type=SUBMISSION,
        title="NDA submission for ABP-450",
    )
    _document(world, "aeon-ind", NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_the_first_module_of_a_rolling_submission_resolves_nothing(world: World) -> None:
    catalyst = _case(world, "larimar-bla")
    first = (
        "Larimar announced that it has submitted the first module of its rolling BLA to the FDA for "
        "nomlabofusp."
    )
    _document(world, _page(first), NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_an_entry_to_begin_a_rolling_submission_is_left_alone(world: World) -> None:
    _company(world, "Larimar Therapeutics, Inc.", "LRMR")
    catalyst = _open(
        world,
        f"Larimar plans to initiate the rolling BLA submission for nomlabofusp in the {H2}.",
        drug="nomlabofusp",
        catalyst_type=SUBMISSION,
        title="Rolling BLA submission for nomlabofusp",
    )
    _document(world, "larimar-bla", NOW + 19 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_an_abstract_accepted_for_presentation_resolves_nothing(world: World) -> None:
    catalyst = _nkarta(world)
    accepted = (
        "Nkarta announced that an abstract on NKX019 was accepted for presentation at ACR Convergence 2026."
    )
    _document(world, _page(accepted), NOW + 9 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_a_presentation_at_another_meeting_resolves_nothing(world: World) -> None:
    catalyst = _nkarta(world)
    other = "Clinical data for NKX019 in lupus nephritis were presented at the EULAR 2026 Congress."
    _document(world, _page(other), NOW + 9 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_an_entry_without_a_drug_is_never_resolved(world: World) -> None:
    _company(world, "Disc Medicine, Inc.", "IRON")
    catalyst = _open(
        world,
        f"Topline results from the Phase 2 APOLLO trial are expected in the {H2}.",
        drug=None,
        trial=_trial(world, "APOLLO"),
        catalyst_type=TOPLINE,
        title="Phase 2 APOLLO topline results",
    )
    _document(
        world,
        _page("Disc today announced positive topline results from the Phase 2 APOLLO trial."),
        NOW + 19 * DAY,
    )
    assert _publish(world, LATER)["events_resolved"] == 0
    assert _status(world, catalyst) == "upcoming"


def test_a_sentence_two_open_entries_both_fit_resolves_neither(world: World) -> None:
    """Two entries of one drug that plain code cannot tell apart from the sentence: nothing happens."""
    _company(world, "Viridian Therapeutics, Inc.", "VRDN")
    kind: dict[str, Any] = {"drug": "VRDN-008", "catalyst_type": TOPLINE}
    # Two drug records of one name (as in ADR 0082), so the writer keeps two entries apart.
    _claim(
        world,
        f"Topline data from the Phase 1 trial of VRDN-008 in thyroid eye disease are expected in the {H2}.",
        title="Phase 1 topline data for VRDN-008 in thyroid eye disease",
        indication="thyroid eye disease",
        **kind,
    )
    _claim(
        world,
        f"Topline data from the Phase 1 trial of VRDN-008 in myasthenia gravis are expected in the {H2}.",
        title="Phase 1 topline data for VRDN-008 in myasthenia gravis",
        indication="myasthenia gravis",
        **kind,
    )
    assert _publish(world, NOW)["catalysts_created"] == 2
    _document(
        world,
        _page("Viridian today reported topline data from the Phase 1 trial of VRDN-008."),
        NOW + 19 * DAY,
    )
    assert _publish(world, LATER)["events_resolved"] == 0
    assert sorted(r.status for r in world.rows(Catalyst)) == ["upcoming", "upcoming"]


# --- It only resolves, once, and the event does not come back ---


def test_resolving_is_safe_to_re_run_and_publishes_nothing_new(world: World) -> None:
    catalyst = _disc(world)
    _document(world, "disc-apollo", NOW + 23 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 1
    counts = (len(world.rows(Claim)), len(world.rows(CatalystChange)), len(world.rows(Catalyst)))
    summary = _publish(world, LATER + DAY)
    assert (summary["events_resolved"], summary["catalysts_created"], summary["catalysts_updated"]) == (
        0,
        0,
        0,
    )
    assert (len(world.rows(Claim)), len(world.rows(CatalystChange)), len(world.rows(Catalyst))) == counts
    assert _status(world, catalyst) == "resolved"


def test_an_older_release_of_the_same_event_is_held(world: World) -> None:
    catalyst = _disc(world)
    older = _claim(
        world,
        f"Topline results from the Phase 2 APOLLO trial of bitopertin are expected in the {H2}.",
        drug="bitopertin",
        drug_id=next(r.id for r in world.rows(Drug) if r.preferred_name == "bitopertin"),
        trial=next(r.id for r in world.rows(Trial) if r.study_name == "APOLLO"),
        catalyst_type=TOPLINE,
        title="Phase 2 APOLLO topline results for bitopertin",
        published=OCT_14 - DAY,
    )  # same dates: never cited, so it stays marked to publish
    _document(world, "disc-apollo", NOW + 23 * DAY)
    summary = _publish(world, LATER)
    assert (summary["events_resolved"], summary["catalysts_created"]) == (1, 0)
    assert summary["top_reasons"] == {HAPPENED_EVENT: 1}
    held = [r for r in world.rows(ClaimCheck) if r.claim_id == older and r.check_name == "safe_to_write"]
    assert [(r.outcome, r.reason) for r in held] == [("fail", HAPPENED_EVENT)]
    assert [r.status for r in world.rows(Catalyst)] == ["resolved"]
    assert _status(world, catalyst) == "resolved"


def test_a_claim_naming_another_phase_of_the_drug_is_not_held(world: World) -> None:
    catalyst = _viridian(world)
    _document(world, "viridian-vrdn-008", NOW + 17 * DAY)
    assert _publish(world, LATER)["events_resolved"] == 1
    drug = next(r.id for r in world.rows(Drug) if r.preferred_name == "VRDN-008")
    _claim(
        world,
        "Topline data from the Phase 3 trial of VRDN-008 are expected in the fourth quarter of 2026.",
        drug="VRDN-008",
        drug_id=drug,
        catalyst_type=TOPLINE,
        title="Phase 3 topline data for VRDN-008",
        date_text="fourth quarter of 2026",
        published=OCT_14 - DAY,
    )
    summary = _publish(world, LATER + DAY)
    assert (summary["catalysts_created"], summary["top_reasons"]) == (1, {})
    assert _status(world, catalyst) == "resolved"


def test_the_hold_follows_what_the_claim_names_and_the_completion_date() -> None:
    company, drug = UUID(int=1), UUID(int=2)
    key = Key(company, TOPLINE, frozenset({drug}), frozenset(), "")
    row = Catalyst.model_validate(
        {
            "catalyst_type": TOPLINE,
            "company_id": company,
            "title": "Topline readout",
            "window_start": date(2026, 7, 1),
            "window_end": date(2026, 12, 31),
            "window_precision": "half",
            "window_raw_text": H2,
            "date_confidence": "company_confirmed",
            "status": "resolved",
        }
    )
    done_at = NOW + 19 * DAY
    facts = frozenset({"mark:phase:2", "mark:stage:topline", "study:apollo", "drug:bitopertin"})
    resolved = LiveCatalyst(row, key, Rank(SourceTier.REGULATOR_OR_SEC, done_at), LATER, facts=facts)
    held = [resolved]
    assert held_by_happened(held, "Topline data from APOLLO of bitopertin are expected in 2H26.")
    assert held_by_happened(held, "Data from the bitopertin program are expected in 2H26.")  # by default
    assert not held_by_happened(held, "Data from the Phase 3 bitopertin trial are expected.")  # another phase
    assert not held_by_happened(held, "Topline data from the Phase 2 AURORA trial are expected in 2H26.")
    assert not held_by_happened(held, "Interim data from the Phase 2 APOLLO trial are expected in 2H26.")
    assert held_by_happened(held, "Topline data from the Phase 2 bitopertin study are expected.")  # the drug


# --- The dry run: counts by kind and a sealed sample, writing nothing ---


def test_sweep_dry_run_prints_counts_and_a_sealed_sample_and_writes_nothing(
    world: World,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    disc = _disc(world)
    disc_company = world.company
    coya = _coya(world)
    _document(world, "disc-apollo", NOW + 23 * DAY, company=disc_company)
    _document(world, "coya-alstars", NOW + 10 * DAY)
    before = (len(world.rows(Claim)), len(world.rows(CatalystChange)))
    private, public = generate_keypair()
    monkeypatch.setenv("CATALYST_DATABASE_URL", database_url)
    argv = ["sweep-happened", "--dry-run", "--seal-to", public, "--snapshot-dir", str(tmp_path)]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    counts_text, sealed = out.split(BEGIN, 1)
    counts = json.loads(counts_text)
    assert counts["would_resolve"] == {ENROLLMENT: 1, TOPLINE: 1}
    assert counts["total"] == 2
    assert "APOLLO" not in counts_text  # names and quotes leave the job only sealed
    sample = json.loads(unseal(BEGIN + sealed, private))
    quotes = sorted(row["quote"] for row in sample["rows"])
    assert any("completed enrollment in the Phase 2 ALSTARS trial of COYA 302" in q for q in quotes)
    assert any("topline results from the Phase 2 APOLLO trial" in q for q in quotes)
    assert {row["catalyst_id"] for row in sample["rows"]} == {str(disc), str(coya)}
    assert (len(world.rows(Claim)), len(world.rows(CatalystChange))) == before
    assert (_status(world, disc), _status(world, coya)) == ("upcoming", "upcoming")


def test_sweep_without_a_key_prints_counts_only(
    world: World,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _disc(world)
    _document(world, "disc-apollo", NOW + 23 * DAY)
    monkeypatch.setenv("CATALYST_DATABASE_URL", database_url)
    assert cli.main(["sweep-happened", "--dry-run", "--snapshot-dir", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["would_resolve"] == {TOPLINE: 1}
    assert "sealed" in captured.err


def test_sweep_needs_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["sweep-happened"]) == 2
    assert "--dry-run" in capsys.readouterr().err
