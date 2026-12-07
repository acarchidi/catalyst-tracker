"""Candidates for reviewed withdrawal: entries a later company release may say happened (ADR 0084).

The pre-publication reviews of the 30 November issue found about 25 published catalysts whose event
had already happened, all still listed as upcoming: topline or interim data already reported
(Viridian VRDN-008, Disc APOLLO, Monte Rosa GFORCE-1, Janux JANX011, Acumen ALTITUDE-AD),
enrollment completed (Coya ALSTARS), a submission done (Larimar's rolling BLA, Arrowhead's sNDA,
Kyverna's BLA, AEON's IND, Immunome's EU MAA validated) and a presentation given (Nkarta at ACR).
The company's own later release said so.

Automatic resolving by word rules was rejected after two Opus reviews of PR #200. This plain code
now only lists candidates, with flags, for a person to check; confirmed ones go on the reviewed
withdrawal list (ADR 0070). It never writes, and the nightly writer does not run it.

The pages in `PAGES` are shaped like those releases (not verbatim copies, and their dates are moved
to fit the test clock).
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
from catalyst.api.read import read_session
from catalyst.collectors.documents import FetchedDocument, store_fetched
from catalyst.db.tables import TABLES
from catalyst.publish.happened import (
    Event,
    Sweep,
    candidate_flags,
    event_marks,
    find_happened,
    happened_sentences,
    sentence_matches,
    study_names,
    venues,
)
from catalyst.publish.write import publish_claims
from catalyst.schemas import (
    Catalyst,
    CatalystChange,
    Claim,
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


# --- One sentence against one open entry: no candidate, a flagged candidate, or a clean one ---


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
VRDN: dict[str, Any] = {"drug": "VRDN-008", "studies": set[str](), "marks": {"phase:1", "stage:topline"}}
ZX: dict[str, Any] = {"drug": "ZX-101", "studies": set[str](), "marks": {"phase:1", "stage:topline"}}
UC: dict[str, Any] = {
    "drug": "ZX-101",
    "studies": set[str](),
    "marks": {"phase:2"},
    "indication": "ulcerative colitis",
}
MG = "Viridian today reported topline data from the Phase 1 trial of VRDN-008 in myasthenia gravis."
TED = "Viridian today reported topline data from the Phase 1 trial of VRDN-008 in thyroid eye disease."
ZX_DATA = "Zenith today reported topline data from the Phase 1 trial of ZX-101"
UC_DATA = "Zenith today reported data from the Phase 2 trial of ZX-101"


def _flags(event: Event, sentence: str) -> list[str]:
    """Return the one candidate's flags; fail when the sentence is no candidate."""
    (flags,) = candidate_flags(event, sentence)
    return flags


@pytest.mark.parametrize(
    ("event", "sentence"),
    [
        (_event(), APOLLO),
        (  # a drug given with its other name in brackets
            _event(drug="veligrotug (VRDN-001)", studies=set(), marks={"phase:3", "stage:topline"}),
            "Viridian reported positive topline data from the Phase 3 trial of VRDN-001.",
        ),
        (  # no region in the entry: the release's regulator does not matter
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
        (_event(**VRDN, indication="thyroid eye disease"), TED),
        # The second Opus review's safe misses on real wording are now clean candidates.
        (_event(), APOLLO.replace(".", " in patients with EPP and XLP.")),
        (_event(indication="EPP"), APOLLO.replace(".", " in EPP and XLP.")),
        (
            _event(**VRDN, indication="thyroid eye disease"),
            TED.replace("thyroid eye disease", "patients with TED"),
        ),
        (_event(**VRDN, indication="TED"), TED.replace("thyroid eye disease", "thyroid eye disease (TED)")),
        (_event(**VRDN), MG),  # the entry states no disease: one side none (ADR 0082)
        (  # a combination entry is matched by its whole name
            _event(**(ZX | {"drug": "ZX-101 in combination with pembrolizumab"})),
            f"{ZX_DATA} in combination with pembrolizumab.",
        ),
        (
            _event(marks={"phase:2", "time:52w"}),
            "Disc reported positive 52-week data from the Phase 2 APOLLO trial of bitopertin.",
        ),
    ],
)
def test_the_same_event_is_a_clean_candidate(event: Event, sentence: str) -> None:
    assert candidate_flags(event, sentence) == [[]]
    assert sentence_matches(event, sentence)


@pytest.mark.parametrize(
    ("event", "sentence"),
    [
        (_event(), APOLLO.replace("APOLLO", "AURORA")),  # another trial both name
        (_event(), APOLLO.replace("Phase 2", "Phase 1b")),  # another phase both state
        (_event(), APOLLO.replace("topline", "interim")),  # another stage both state
        (_event(), APOLLO.replace("bitopertin", "DISC-0974")),  # another drug
        (_event(drug=""), APOLLO),  # an entry without a drug
        (_event(), APOLLO.replace("today", "in June 2026")),  # dated before the entry's own source
        (_event(), APOLLO.replace("today", "in 2025")),
        (
            _event(marks={"phase:1", "stage:topline", "part:b"}, studies=set(), drug="VRDN-008"),
            "Viridian reported positive topline data from Part A of the Phase 1 trial of VRDN-008.",
        ),
        (  # 12-week data against a 52-week entry (Opus review at b9df5f2, finding 3)
            _event(marks={"phase:2", "time:52w"}),
            "Disc reported positive 12-week data from the Phase 2 APOLLO trial of bitopertin.",
        ),
        (
            _event(SUBMISSION, "ABP-450", marks={"app:ind"}, studies=set()),
            "AEON submitted an NDA for ABP-450.",
        ),
        (
            _event(SUBMISSION, "varegacestat", marks={"app:maa", "region:eu"}, studies=set()),
            "Immunome submitted a BLA for varegacestat.",
        ),
        (
            _event(CONFERENCE, "NKX019", marks=set(), studies=set(), venues={"acr convergence"}),
            "Data for NKX019 were presented at the EULAR 2026 Congress.",
        ),
        (
            _event(ENROLLMENT, "COYA 302", marks={"phase:2"}, studies={"alstars"}),
            "Coya completed enrollment in the Phase 2 ALSTARS trial of COYA 3021.",  # not the drug's name
        ),
        (_event(), "Disc expects to announce topline results from the Phase 2 APOLLO trial of bitopertin."),
    ],
)
def test_a_plain_contradiction_or_a_plan_is_no_candidate(event: Event, sentence: str) -> None:
    assert candidate_flags(event, sentence) == []


@pytest.mark.parametrize(
    ("event", "sentence", "flag"),
    [
        (_event(), APOLLO.replace(" topline", ""), "the entry names stage:topline; the release does not"),
        (_event(), APOLLO.replace("the Phase 2 APOLLO trial", "a Phase 2 trial"), "the entry's study"),
        (_event(studies=set()), APOLLO, "names a study the entry does not: apollo"),
        (
            _event(CONFERENCE, "NKX019", marks=set(), studies=set(), venues=set()),
            "Data for NKX019 were presented at ACR Convergence 2026.",
            "meeting",
        ),
        (
            _event(marks={"phase:1", "stage:topline"}, studies=set(), drug="VRDN-008"),
            "Viridian reported positive topline data from Part A of the Phase 1 trial of VRDN-008.",
            "part:a",
        ),
        # The first Opus review (at b9df5f2): another disease, combinations, parts of a study.
        (_event(**VRDN, indication="thyroid eye disease"), MG, "another disease"),
        (_event(**VRDN, indication_matched="thyroid eye disease"), MG, "another disease"),
        (
            _event(**VRDN, indication="thyroid eye disease", known_indications={"myasthenia gravis"}),
            MG.replace(" in myasthenia gravis", ", a myasthenia gravis study"),
            "another disease",
        ),
        (_event(**VRDN), MG.replace("in myasthenia gravis", "and pembrolizumab"), "another treatment"),
        (_event(**ZX), f"{ZX_DATA} administered in combination with pembrolizumab.", "another treatment"),
        (_event(**ZX), f"{ZX_DATA} dosed with pembrolizumab.", "another treatment"),
        (_event(**ZX), f"{ZX_DATA} given with Keytruda.", "another treatment"),
        (_event(**ZX), f"{ZX_DATA} plus chemotherapy.", "another treatment"),
        (
            _event(marks={"phase:2"}),
            "Disc reported positive 12-week data from the Phase 2 APOLLO trial of bitopertin.",
            "time:12w",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported data from the first cohort of patients in the Phase 2 APOLLO trial of bitopertin.",
            "subset:first",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported initial data from the Phase 2 APOLLO trial of bitopertin.",
            "subset:initial",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported data from the first 20 patients in the Phase 2 APOLLO trial of bitopertin.",
            "subset:first",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported data from the dose-escalation portion of the Phase 2 APOLLO trial of bitopertin.",
            "subset:dose-escalation",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported data from the open-label extension of the Phase 2 APOLLO trial of bitopertin.",
            "subset:extension",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported data from the low-dose arm of the Phase 2 APOLLO trial of bitopertin.",
            "subset:arm",
        ),
        (
            _event(marks={"phase:2"}),
            "Disc reported data from the Japanese sub-study of the Phase 2 APOLLO trial of bitopertin.",
            "subset:sub-study",
        ),
        # The second Opus review (at d746c05): more combination wording, diseases and parts.
        (_event(**ZX), f"{ZX_DATA} with chemotherapy.", "another treatment"),
        (_event(**ZX), f"{ZX_DATA} with a PD-1 inhibitor.", "another treatment"),
        (_event(**ZX), f"{ZX_DATA} added to standard of care.", "another treatment"),
        (_event(**ZX), f"{ZX_DATA} on top of background therapy.", "another treatment"),
        (_event(**UC), f"{UC_DATA} in hidradenitis suppurativa.", "another disease"),
        (_event(**UC), f"{UC_DATA} in Crohn's.", "another disease"),
        (_event(**UC), f"{UC_DATA} in GvHD.", "another disease"),
        (_event(**UC), f"{UC_DATA} at the 300 mg dose.", "subset:dose"),
        (_event(**UC), f"{UC_DATA} in the Japanese cohort.", "subset:group"),
    ],
)
def test_anything_less_sure_is_a_candidate_with_a_flag_for_the_reader(
    event: Event, sentence: str, flag: str
) -> None:
    flags = _flags(event, sentence)
    assert any(flag in f for f in flags), flags
    assert not sentence_matches(event, sentence)


@pytest.mark.parametrize(
    ("sentence", "kind"),
    [
        ("Arrowhead submitted an application for Orphan Drug Designation for plozasiran.", SUBMISSION),
        (
            "Arrowhead submitted an application for Breakthrough Therapy designation for plozasiran.",
            SUBMISSION,
        ),
        ("The FDA accepted the application for Breakthrough Therapy designation for plozasiran.", ACCEPTANCE),
        ("Nkarta presented a trial-in-progress poster for NKX019 at ACR Convergence 2026.", CONFERENCE),
    ],
)
def test_a_designation_or_a_trial_in_progress_poster_is_no_statement(sentence: str, kind: str) -> None:
    assert happened_sentences(sentence, kind) == []


def test_marks_read_time_points_and_parts_of_a_study() -> None:
    assert event_marks("reported positive 12-week data") == {"time:12w"}
    assert event_marks("data at Week 24 and Month 12") == {"time:24w", "time:12m"}
    assert event_marks("initial data from the first cohort of patients") == {"subset:initial", "subset:first"}
    assert event_marks("the dose-escalation portion") == {"subset:dose-escalation", "subset:portion"}
    assert event_marks("the low-dose arm of the sub-study") == {"subset:arm", "subset:sub-study"}
    assert event_marks("at the 300 mg dose in the Japanese cohort") == {
        "subset:dose",
        "subset:group",
        "region:jp",
    }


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
    "may",
    "aims to",
    "could",
    "would",
]


@given(st.sampled_from(_PAST), st.sampled_from(_FUTURE), st.sampled_from(["present", "report", "share"]))
def test_future_or_conditional_wording_anywhere_is_never_a_candidate(
    past: str, future: str, verb: str
) -> None:
    assert sentence_matches(_event(), f"{past}.")
    assert candidate_flags(_event(), f"{past}, and Disc {future} {verb} more data in 2027.") == []
    assert candidate_flags(_event(), f"Disc {future} confirm that {past[0].lower()}{past[1:]}.") == []


_STUDY = st.from_regex(r"[A-Z]{4,8}-[1-9]", fullmatch=True)  # study names like GFORCE-1, never a word


@given(_STUDY, _STUDY, st.sampled_from(["trial", "study"]))
def test_a_sentence_is_a_candidate_only_for_the_entry_s_own_trial(mine: str, other: str, word: str) -> None:
    assume(mine != other)
    event = _event(studies={mine.replace("-", "").casefold()})
    sentence = f"Disc announced positive topline results from the Phase 2 {{}} {word} of bitopertin."
    assert sentence_matches(event, sentence.format(mine))
    assert candidate_flags(event, sentence.format(other)) == []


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


def _sweep(world: World) -> Sweep:
    with read_session(world.factory) as session:
        return find_happened(session, world.store)


def _rows(world: World) -> tuple[int, int, int]:
    return len(world.rows(Claim)), len(world.rows(CatalystChange)), len(world.rows(Catalyst))


def _claims_of(world: World, catalyst_id: UUID) -> set[UUID]:
    return {c.claim_id for c in world.rows(CatalystChange) if c.catalyst_id == catalyst_id}


def test_viridian_is_listed_with_its_claims_sentence_and_link_and_nothing_is_written(world: World) -> None:
    catalyst = _viridian(world)
    document = _document(world, "viridian-vrdn-008", NOW + 17 * DAY)
    before = _rows(world)
    (found,) = _sweep(world).found
    assert (found.entry.live.row.id, found.document.id, found.flags) == (catalyst, document, ())
    assert set(found.entry.claims) == _claims_of(world, catalyst)
    assert found.statement.sentence.startswith("WALTHAM, Mass., Nov. 4, 2026")
    assert found.statement.sentence.endswith("from its Phase 1 trial of VRDN-008 in healthy volunteers.")
    assert _rows(world) == before
    assert _status(world, catalyst) == "upcoming"


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_real_case_is_a_clean_candidate(world: World, name: str) -> None:
    catalyst = _case(world, name)
    _document(world, name, NOW + 20 * DAY)
    (found,) = _sweep(world).found
    assert (found.entry.live.row.id, found.kind, found.flags) == (catalyst, CASES[name]["kind"], ())


@pytest.mark.parametrize("make", [_disc, _coya, _nkarta])
def test_the_other_real_cases_are_clean_candidates(world: World, make: Any) -> None:
    catalyst = make(world)
    page = {_disc: "disc-apollo", _coya: "coya-alstars", _nkarta: "nkarta-acr"}[make]
    _document(world, page, NOW + 9 * DAY)
    (found,) = _sweep(world).found
    assert (found.entry.live.row.id, found.flags) == (catalyst, ())


def test_the_nightly_writer_no_longer_resolves_or_holds_anything(world: World) -> None:
    catalyst = _disc(world)
    _document(world, "disc-apollo", NOW + 23 * DAY)
    summary = _publish(world, LATER)
    assert "events_resolved" not in summary
    assert _status(world, catalyst) == "upcoming"
    assert len(_sweep(world).found) == 1


@pytest.mark.parametrize(
    "page",
    [
        _page(
            "Disc expects to announce topline results from the Phase 2 APOLLO trial of bitopertin this year."
        ),
        _page("Disc today announced positive topline results from the Phase 2 AURORA trial of bitopertin."),
        _page(
            "Disc reports quarterly results.",
            "About Disc Medicine",
            "Disc announced positive topline results from the Phase 2 APOLLO trial of bitopertin.",
        ),
        "<html><body><p>Exhibit 99.1</p><p style='display:none'>Disc today announced positive topline"
        " results from the Phase 2 APOLLO trial of bitopertin.</p><p>Disc reports results.</p></body></html>",
    ],
)
def test_a_plan_another_trial_boilerplate_or_hidden_text_is_no_candidate(world: World, page: str) -> None:
    _disc(world)
    _document(world, page, NOW + 19 * DAY)
    assert _sweep(world).found == []


def test_an_older_release_or_another_company_s_is_no_candidate(world: World) -> None:
    _disc(world)
    _document(world, "disc-apollo", OCT_14 - DAY)
    other = world.add(Company(cik=99_999, name="Other Bio, Inc.", sic_code="2834"))
    _document(world, "disc-apollo", NOW + 19 * DAY, company=other)
    assert _sweep(world).found == []


def test_a_sentence_two_entries_fit_lists_both_for_the_reader(world: World) -> None:
    _company(world, "Viridian Therapeutics, Inc.", "VRDN")
    for disease in ("thyroid eye disease", "myasthenia gravis"):  # two drug records of one name (ADR 0082)
        _claim(
            world,
            f"Topline data from the Phase 1 trial of VRDN-008 in {disease} are expected in the {H2}.",
            drug="VRDN-008",
            catalyst_type=TOPLINE,
            title=f"Phase 1 topline data for VRDN-008 in {disease}",
            indication=disease,
        )
    assert _publish(world, NOW)["catalysts_created"] == 2
    _document(world, _page(MG), NOW + 19 * DAY)
    found = _sweep(world).found
    assert len(found) == 2
    assert {bool(c.flags) for c in found} == {False, True}  # the thyroid eye disease entry is flagged


# --- The command: counts in plain text, candidates only sealed or in a private file ---


def test_sweep_prints_counts_and_every_candidate_sealed_and_writes_nothing(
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
    before = _rows(world)
    private, public = generate_keypair()
    monkeypatch.setenv("CATALYST_DATABASE_URL", database_url)
    assert cli.main(["sweep-happened", "--seal-to", public, "--snapshot-dir", str(tmp_path)]) == 0
    counts_text, sealed = capsys.readouterr().out.split(BEGIN, 1)
    counts = json.loads(counts_text)
    assert counts["entries_with_candidates"] == {ENROLLMENT: 1, TOPLINE: 1}
    assert (counts["entries_total"], counts["entries_with_an_unflagged_sentence"]) == (2, 2)
    assert "APOLLO" not in counts_text  # names and quotes leave the job only sealed
    rows = json.loads(unseal(BEGIN + sealed, private))["rows"]
    assert {row["catalyst_id"] for row in rows} == {str(disc), str(coya)}
    for row in rows:
        assert set(row["claim_ids"]) == {str(c) for c in _claims_of(world, UUID(row["catalyst_id"]))}
        assert row["document_url"].startswith("https://www.sec.gov/")
        assert row["company"] in {"Disc Medicine, Inc.", "Coya Therapeutics, Inc."}
    assert any("completed enrollment in the Phase 2 ALSTARS trial of COYA 302" in r["quote"] for r in rows)
    assert _rows(world) == before
    assert (_status(world, disc), _status(world, coya)) == ("upcoming", "upcoming")


def test_sweep_writes_a_private_file_for_the_workflow_to_seal(
    world: World,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _disc(world)
    _document(world, "disc-apollo", NOW + 23 * DAY)
    out = tmp_path / "happened.json"
    monkeypatch.setenv("CATALYST_DATABASE_URL", database_url)
    argv = ["sweep-happened", "--out", str(out), "--snapshot-dir", str(tmp_path)]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["entries_with_candidates"] == {TOPLINE: 1}
    (row,) = json.loads(out.read_text())["rows"]
    assert "topline results from the Phase 2 APOLLO trial" in row["quote"]
    assert cli.main(argv) == 1  # never overwrites
    assert "already exists" in capsys.readouterr().err


def test_sweep_without_a_key_or_file_prints_counts_only(
    world: World,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _disc(world)
    _document(world, "disc-apollo", NOW + 23 * DAY)
    monkeypatch.setenv("CATALYST_DATABASE_URL", database_url)
    assert cli.main(["sweep-happened", "--snapshot-dir", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["entries_with_candidates"] == {TOPLINE: 1}
    assert "--seal-to" in captured.err


def test_sweep_refuses_a_bad_key_before_reading(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["sweep-happened", "--seal-to", "not-a-key"]) == 2
    assert "Nothing read" in capsys.readouterr().err
