"""Events that already happened: a later company release resolves the open entry (ADR 0084).

The extractor reads forward-looking statements only, so a release saying "announced positive
topline results" or "completed enrollment" never makes a claim that updates the entry whose
"topline data in 2H 2026" window it fulfils; the entry stayed listed as upcoming. ADR 0080 did this
for mergers only. This plain code, run by the writer beside it, does it for six kinds of event:
topline (and interim) readouts, enrollment completion, regulatory submissions (NDA, BLA, MAA, IND,
sNDA), regulatory acceptance, and conference presentations.

For each open entry of those types, it reads the company's own releases (8-K Exhibit 99) published
after the source of the entry's current window, outside any "About ..." or forward-looking section,
and looks for one visible sentence that says, in the past or perfect tense, that the event happened.
The sentence must also:
- name the entry's drug, by ADR 0062's name rule; an entry without a drug is never resolved;
- name the entry's trial or study when the entry has one, and no other; and none when it has none;
- state the same phase, stage (interim, final, topline), part or cohort, and application (NDA, BLA,
  MAA, IND ...) as the entry, and the same regulator or region where the entry states one;
- for a presentation, name the entry's one meeting;
- hold no future or conditional word anywhere ("expects", "plans", "will", "on track", "if"), no
  denial or history word before its statement ("not", "previously", "following"), and no date
  before the entry's own source.
A sentence that fits two open entries of one type resolves neither. When unsure, nothing happens.

A match becomes a claim of its own (agent `event_resolver`, the sentence as its verbatim quote,
placed in the stored copy's text), and a `status` change to `resolved` citing it, later than the
entry's last change. It never creates or moves an entry and never publishes anything new; a
resolved entry is open no more, so a re-run finds nothing to do.
"""

from __future__ import annotations

import calendar
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from catalyst.db.tables import TABLES
from catalyst.extract.agent import ROLE
from catalyst.extract.injection import invisible_characters
from catalyst.extract.run import NEW_YORK, TEXT_TYPES
from catalyst.extract.strict_text import visible_text
from catalyst.extract.text import TEXT_VERSION, document_text, find_quote
from catalyst.logs import log_event
from catalyst.mesh import normal_words
from catalyst.publish.closed_deals import sentence_spans
from catalyst.publish.duplicates import title_marks
from catalyst.publish.live import EVENT_RESOLVER, LiveCatalyst, claim_value, load_live
from catalyst.references import load_reference_data
from catalyst.schemas import (
    Catalyst,
    CatalystChange,
    CatalystField,
    CatalystStatus,
    CatalystTrial,
    CatalystType,
    Claim,
    ClaimSubject,
    Company,
    CompanyDocument,
    Indication,
    SourceDocument,
    Trial,
)
from catalyst.schemas.entities import MAX_QUOTE_CHARS
from catalyst.snapshots import SnapshotStore, SnapshotStoreError, snapshot_key
from catalyst.verify.second import SameDrug, drug_names_agree, name_key
from catalyst.verify.second_run import same_drug_rule

__all__ = [
    "EVENT_RESOLVER",
    "HAPPENED_EVENT",
    "Event",
    "Resolution",
    "Sweep",
    "event_marks",
    "find_happened",
    "happened_sentences",
    "held_by_happened",
    "resolve_happened",
    "sample_rows",
    "sentence_matches",
    "study_names",
    "venues",
]

RULE_VERSION = "1.0.0"
PROMPT_ID = "happened_events"  # no prompt: plain code; the field names the rule set and its version
PROVIDER = MODEL = "plain code"
FIELD_PREFIX = "happened:"
HAPPENED_EVENT = "the event already happened; an older release cannot reopen it"
RELEASES = "8-K EX-99%"  # every Exhibit 99 of an 8-K: the company's own releases filed with the SEC
OPEN = (CatalystStatus.UPCOMING.value, CatalystStatus.SLIPPED.value)
INTERIM = "interim_data"  # a topline readout entry whose stage is interim, counted on its own
SAMPLE_SIZE = 40

_log = logging.getLogger(__name__)

TOPLINE = CatalystType.TOPLINE_READOUT.value
ENROLLMENT = CatalystType.ENROLLMENT_COMPLETION.value
SUBMISSION = CatalystType.REGULATORY_SUBMISSION.value
ACCEPTANCE = CatalystType.REGULATORY_ACCEPTANCE.value
CONFERENCE = CatalystType.CONFERENCE_PRESENTATION.value
TYPES = (TOPLINE, ENROLLMENT, SUBMISSION, ACCEPTANCE, CONFERENCE)

# --- The past-tense sentence ---

_I = re.IGNORECASE
_WORDS = r"(?:[\w'\u2019-]+[\s,]+)"
_NEWS = r"(?:announced|reported|released|shared|disclosed|unveiled)"
_PERFECT = r"(?:(?:has|have|had)\s+)?"
_PASSIVE = r"(?:was|were|is|has\s+been|have\s+been|had\s+been)"
_READOUT = (
    re.compile(
        rf"\b{_PERFECT}{_NEWS}\s+(?:that\s+)?(?P<gap>{_WORDS}{{0,7}}?)(?:data|results|readout|findings)\b", _I
    ),
    re.compile(rf"\b(?:data|results|readout|findings)\b[^.;:]{{0,100}}?\b{_PASSIVE}\s+{_NEWS}\b", _I),
    re.compile(
        r"\b(?:met|achieved)\s+(?:its|the|both|all)\s+(?:[\w-]+\s+){0,3}?(?:primary|co-primary)\s+"
        r"(?:[\w-]+\s+)?endpoints?\b",
        _I,
    ),
)
# Words between "reported" and "data" that make it another event: later or other data, or results
# that are not a trial's ("new data", "financial results", "preclinical data", "the design").
_NOT_READOUT = re.compile(
    r"\b(?:financial|quarter\w*|earnings|business|corporate|operating|full-year|preclinical|nonclinical|"
    r"animal|vitro|vivo|presentation|poster|abstract|plans?|design|initiation|dosing|enrollment|update[ds]?|"
    r"additional|new|longer-term|long-term|follow-up|extension)\b",
    _I,
)
_ENROLL = r"(?:enrollment|enrolment|randomization|randomisation)"
_ENROLLED = (
    re.compile(rf"\b{_PERFECT}completed\s+(?:[\w-]+\s+){{0,3}}?{_ENROLL}\b", _I),
    re.compile(
        rf"\b{_ENROLL}\b[^.;:]{{0,100}}?\b(?:{_PASSIVE}|is\s+now)\s+(?:now\s+)?(?:fully\s+)?completed?\b", _I
    ),
    re.compile(r"\b(?:is|was|has\s+been|is\s+now)\s+fully\s+(?:enrolled|randomized)\b", _I),
    re.compile(
        r"\b(?:enrolled|randomized)\s+(?:the|its)\s+(?:final|last)\s+(?:patient|participant|subject)\b", _I
    ),
    re.compile(
        r"\b(?:last|final)\s+(?:patient|participant|subject)\s+(?:was\s+|has\s+been\s+)?(?:enrolled|randomized)\b",
        _I,
    ),
    re.compile(rf"\b{_NEWS}\s+(?:the\s+)?completion\s+of\s+(?:[\w-]+\s+){{0,3}}?{_ENROLL}\b", _I),
)
_APPLICATION = r"(?:NDA|BLA|MAA|IND|sNDA|sBLA|CTA|application|submission|dossier|filing)s?"
_SUBMITTED = (
    re.compile(
        rf"\b{_PERFECT}(?:successfully\s+)?(?:submitted|filed)\s+(?:[\w-]+\s+){{0,6}}?{_APPLICATION}\b", _I
    ),
    re.compile(
        rf"\b{_PERFECT}(?:successfully\s+)?completed\s+(?:the\s+|its\s+|our\s+)?(?:[\w-]+\s+){{0,4}}?(?:submission|filing)\b",
        _I,
    ),
    re.compile(
        rf"\b{_APPLICATION}\b[^.;:]{{0,100}}?\b{_PASSIVE}\s+(?:successfully\s+)?(?:submitted|filed|completed)\b",
        _I,
    ),
    re.compile(
        rf"\b{_NEWS}\s+(?:the\s+)?(?:successful\s+)?(?:completion\s+of\s+(?:the\s+|its\s+)?(?:[\w-]+\s+){{0,3}}?)?(?:submission|filing)\s+of\b",
        _I,
    ),
)
# A part, a start, or not an application at all: the first module of a rolling submission, a patent.
_NOT_SUBMITTED = re.compile(
    r"\b(?:modules?|portions?|components?|parts?\s+of|first\s+part|initiat\w*|began|begun|begin\w*|start\w*|"
    r"commenc\w*|patents?|abstracts?|trademarks?|8-K|10-Q|10-K|proxy|response|comments?|briefing|"
    r"designations?|orphan|breakthrough|fast[\s-]track|rare\s+pediatric|RMAT)\b",
    _I,
)
# A designation request is not an application for approval (Opus review of PR #200, nit a).
_DESIGNATION = re.compile(
    r"\b(?:designations?|orphan|breakthrough|fast[\s-]track|rare\s+pediatric|RMAT)\b", _I
)
# A poster on a trial's design is not its data (Opus review of PR #200, nit b).
_NOT_DATA = re.compile(
    r"\btrial[\s-]in[\s-]progress\b|(?-i:\bTiP\b)|\b(?:study\s+)?design\b|\brationale\b", _I
)
_ROLLING = re.compile(r"\brolling\b", _I)
_COMPLETED = re.compile(r"\bcomplet(?:ed|ion)\b", _I)
_ACCEPTED_APPLICATION = re.compile(
    r"\b(?:NDA|BLA|MAA|sNDA|sBLA|application|submission|filing|dossier)s?\b", _I
)
_ACCEPTED = (
    re.compile(
        r"\b(?:(?:has|have|had)\s+)?(?:formally\s+)?(?:accepted|validated)\s+(?:for\s+(?:filing|review|"
        r"priority\s+review|standard\s+review|substantive\s+review)\b|(?:the|its|our|an?|their)\s+)",
        _I,
    ),
    re.compile(
        rf"\b{_APPLICATION}\b[^.;:]{{0,100}}?\b{_PASSIVE}\s+(?:formally\s+)?(?:accepted|validated)\b", _I
    ),
    re.compile(
        rf"\b{_NEWS}\s+(?:that\s+)?(?:the\s+)?(?:[\w'\u2019-]+\s+){{0,3}}?(?:acceptance|validation)\s+of\b",
        _I,
    ),
)
_PRESENTED = (
    re.compile(r"\bpresented\s+(?:[\w'\u2019-]+[\s,]+){0,10}?(?:at|during)\s", _I),
    re.compile(rf"\b{_PASSIVE}\s+presented\b", _I),
    re.compile(r"\b(?:delivered|gave)\s+(?:an?\s+)?(?:[\w-]+\s+){0,2}?presentation\b", _I),
)
_KINDS: Mapping[str, tuple[tuple[re.Pattern[str], ...], ...]] = {
    TOPLINE: (_READOUT,),
    ENROLLMENT: (_ENROLLED,),
    SUBMISSION: (_SUBMITTED, _ACCEPTED),  # an application validated or accepted was submitted
    ACCEPTANCE: (_ACCEPTED,),
    CONFERENCE: (_PRESENTED,),
}
# A word anywhere in the sentence that makes it a plan or a condition, not news.
_FUTURE = re.compile(
    r"\b(?:expect\w*|anticipat\w*|will|would|shall|(?-i:may)|might|could|should|intend\w*|plan(?:s|ned|ning)?|"
    r"on\s+track|to\s+be|aim\w*|seek\w*|if|unless|whether|once|upon|until|pending|subject\s+to|scheduled|"
    r"upcoming|forthcoming|look\w*\s+forward|selected\s+for|"
    r"accepted\s+for\s+(?:an?\s+)?(?:[\w-]+\s+){0,2}?presentation|"
    r"to\s+(?:present|report|share|announce|submit|file|complete|begin|initiate|start|enroll|release|disclose|"
    r"host|validate|accept))\b",
    _I,
)
# A word before the statement (or inside it) that denies it or makes it history.
_NOT_NEWS = re.compile(
    r"\b(?:not|no|never|yet|previously|earlier|formerly|already|historically|following|after|before|"
    r"prior\s+to|since|when|as\s+of|in\s+addition\s+to)\b",
    _I,
)
_NOT_CLINICAL = re.compile(r"\b(?:preclinical|nonclinical|non-clinical|financial)\b", _I)
_ABOUT = re.compile(r"^\s*About\b")
# Where the companies' boilerplate starts: an "About ..." heading or the forward-looking statements.
_BOILERPLATE = re.compile(
    r"(?m)^[ \t]*(?:About\s+[A-Z][^\n]{0,80}|(?:Cautionary\s+(?:Note|Statement)|Forward[\s-]Looking\s+"
    r"Statements?|Safe\s+Harbor)[^\n]{0,60})$"
)


@dataclass(frozen=True)
class Statement:
    """A sentence that says an event happened, where it stands in its text, and where its statement is."""

    start: int
    end: int
    sentence: str
    at: int = 0


def _statement_at(sentence: str, catalyst_type: str) -> int | None:
    """Return where the sentence states, as news, that an event of this type happened; else None."""
    groups = _KINDS.get(catalyst_type)
    if groups is None or _FUTURE.search(sentence) or _NOT_CLINICAL.search(sentence):
        return None
    for group in groups:
        for pattern in group:
            for found in pattern.finditer(sentence):
                if _NOT_NEWS.search(sentence[: found.end()]):
                    continue
                if group is _READOUT and (gap := found.groupdict().get("gap")) and _NOT_READOUT.search(gap):
                    continue
                if group is _SUBMITTED and (
                    _NOT_SUBMITTED.search(sentence)
                    or (_ROLLING.search(sentence) and not _COMPLETED.search(sentence))
                ):
                    continue
                if group is _ACCEPTED and (
                    not _ACCEPTED_APPLICATION.search(sentence) or _DESIGNATION.search(sentence)
                ):
                    continue
                if group is _PRESENTED and _NOT_DATA.search(sentence):
                    continue
                return found.start()
    return None


def happened_sentences(text: str, catalyst_type: str) -> list[Statement]:
    """Return each sentence of `text` saying, in the past or perfect tense, that an event of a type happened.

    A sentence that opens an "About ..." paragraph is boilerplate and never counts.
    """
    found: list[Statement] = []
    for start, end in sentence_spans(text):
        raw = text[start:end]
        sentence = raw.strip()
        if not sentence or len(sentence) > MAX_QUOTE_CHARS or _ABOUT.match(sentence):
            continue
        at = _statement_at(sentence, catalyst_type)
        if at is None:
            continue
        offset = start + raw.index(sentence)
        found.append(Statement(offset, offset + len(sentence), sentence, at))
    return found


# --- What a sentence or an entry names: marks, studies, meetings, the drug ---

_PART = re.compile(r"\bPart\s+([A-Z]|\d+)\b")
_COHORT = re.compile(r"\b[Cc]ohort\s+([A-Z]|\d+)\b")
_NOT_INVESTIGATIONAL = r"(?<!investigational\s)(?<!supplemental\s)"
_APPLICATIONS = (
    ("snda", r"\bsNDA\b|(?i:\bsupplemental\s+new\s+drug\s+application\b)"),
    ("sbla", r"\bsBLA\b|(?i:\bsupplemental\s+biologics?\s+licen[cs]e\s+application\b)"),
    ("nda", rf"\bNDA\b|(?i:{_NOT_INVESTIGATIONAL}\bnew\s+drug\s+application\b)"),
    ("bla", rf"\bBLA\b|(?i:{_NOT_INVESTIGATIONAL}\bbiologics?\s+licen[cs]e\s+application\b)"),
    ("maa", r"\bMAA\b|(?i:\bmarketing\s+authori[sz]ation\s+application\b)"),
    ("ind", r"\bIND\b|(?i:\binvestigational\s+new\s+drug\b)"),
    ("cta", r"\bCTA\b|(?i:\bclinical\s+trial\s+application\b)"),
)
_APPLICATION_PATTERNS = tuple((name, re.compile(pattern)) for name, pattern in _APPLICATIONS)
_APPLICATION_REGION = {"nda": "us", "snda": "us", "bla": "us", "sbla": "us", "maa": "eu"}
# A time point ("12-week", "Week 24") and a part of a study ("initial", "the first 20 patients", "the
# dose-escalation portion", "the open-label extension", "the low-dose arm") name a part of the event,
# not the whole: they must be the same on both sides (Opus review of PR #200, finding 3).
_TIME = re.compile(r"\b(\d{1,3})[\s-]*(week|wk|month|mo)s?\b", _I)
_TIME_AT = re.compile(r"\b(week|month)\s+(\d{1,3})\b", _I)
_SUBSETS = tuple(
    (name, re.compile(pattern, _I))
    for name, pattern in (
        ("initial", r"\binitial\b"),
        ("preliminary", r"\bpreliminary\b"),
        ("first", r"\bfirst\s+(?:\d+\s+)?(?:cohorts?|patients|participants|subjects)\b"),
        ("dose-escalation", r"\bdose[\s-]escalation\b"),
        ("dose-expansion", r"\b(?:dose[\s-])?expansion\b"),
        ("extension", r"\bextension\b|(?-i:\bOLE\b)"),
        ("sub-study", r"\bsub[\s-]?stud(?:y|ies)\b"),
        ("arm", r"\barms?\b"),
        ("portion", r"\bportions?\b"),
    )
)
# Must be the same on both sides (ADR 0082's strictness): one side naming a mark the other lacks is unsure.
_STRICT_KINDS = ("phase", "stage", "part", "cohort", "app", "time", "subset")


def event_marks(text: str) -> frozenset[str]:
    """Return what the text says of phase, stage, part, cohort, time point, application and region.

    ADR 0082's `title_marks`, plus "part:b", "cohort:2", a time point ("time:12w", "time:24w" for
    "Week 24"), a part of a study ("subset:initial", "subset:first", "subset:extension" ...) and the
    application ("app:bla"); an NDA,
    BLA or their supplements also say `region:us` and an MAA `region:eu`, however they are written.
    """
    marks = set(title_marks(text))
    marks |= {f"part:{m.group(1).casefold()}" for m in _PART.finditer(text)}
    marks |= {f"cohort:{m.group(1).casefold()}" for m in _COHORT.finditer(text)}
    marks |= {f"time:{int(m.group(1))}{m.group(2)[0].casefold()}" for m in _TIME.finditer(text)}
    marks |= {f"time:{int(m.group(2))}{m.group(1)[0].casefold()}" for m in _TIME_AT.finditer(text)}
    marks |= {f"subset:{name}" for name, pattern in _SUBSETS if pattern.search(text)}
    applications = {name for name, pattern in _APPLICATION_PATTERNS if pattern.search(text)}
    marks |= {f"app:{name}" for name in applications}
    marks |= {f"region:{_APPLICATION_REGION[name]}" for name in applications if name in _APPLICATION_REGION}
    return frozenset(marks)


def _marks_agree(entry: frozenset[str], sentence: frozenset[str]) -> bool:
    """Say whether the sentence states the entry's marks.

    The same phase, stage, part, cohort, time point, part of the study and application, and no
    other (ADR 0082's strictness); and
    the entry's regulator or region, where the entry states one.
    """
    for kind in _STRICT_KINDS:
        if {m for m in entry if m.startswith(f"{kind}:")} != {
            m for m in sentence if m.startswith(f"{kind}:")
        }:
            return False
    regions = {m for m in entry if m.startswith("region:")}
    return not regions or regions == {m for m in sentence if m.startswith("region:")}


_CODE = r"[A-Z][A-Z0-9]*(?:[-\u2013][A-Z0-9]+)*"
_PHASE_WORDS = r"[Pp]hase\s*(?:[1-4]|I{1,3}|IV)[ab]?(?:\s*/\s*(?:[1-4]|I{1,3}|IV)[ab]?)?"
_STUDY_AFTER_PHASE = re.compile(rf"\b{_PHASE_WORDS}\s+({_CODE})(?![\w-])")
_STUDY_BEFORE_WORD = re.compile(rf"(?<![\w-])({_CODE})\s+(?:[a-z][a-z-]*\s+)?(?:trials?|stud(?:y|ies))\b")
_NOT_STUDIES = frozenset(
    {"fda", "ema", "bla", "nda", "maa", "ind", "cta", "snda", "sbla", "pdufa", "us", "eu", "uk", "usa"}
    | {"phase", "trial", "trials", "study", "studies", "ole", "rct", "iit"}
)
_NCT = re.compile(r"^nct\d{8}$")


def _studies(text: str) -> dict[str, str]:
    """Return {key: name as written} for each study the text names.

    A study is a code word after "Phase 2" or before "trial" or "study" ("the Phase 2 APOLLO
    trial", "the GFORCE-1 study").
    """
    found: dict[str, str] = {}
    for pattern in (_STUDY_AFTER_PHASE, _STUDY_BEFORE_WORD):
        for match in pattern.finditer(text):
            name = match.group(1)
            key = name_key(name)
            letters = sum(ch.isalpha() for ch in name)
            if letters >= 2 and len(key) >= 3 and key not in _NOT_STUDIES and not _NCT.match(key):
                found[key] = name
    return found


def study_names(text: str) -> frozenset[str]:
    """Return the studies the text names, as comparable keys ("GFORCE-1" is "gforce1")."""
    return frozenset(_studies(text))


_TOKEN = re.compile(r"[\w][\w\u2013-]*")


def _named_studies(text: str, known: frozenset[str], drug: str, same_drug: SameDrug) -> frozenset[str]:
    """Return the studies the text names: written as one, or a known study's name; never the drug."""
    found = {key for key, name in _studies(text).items() if not drug_names_agree(name, drug, same_drug)}
    words = [m.group(0) for m in _TOKEN.finditer(text)]
    for size in (1, 2):
        for i in range(len(words) - size + 1):
            key = name_key(" ".join(words[i : i + size]))
            if key in known:
                found.add(key)
    return frozenset(found)


_VENUE_WORD = r"(?:[A-Z][\w'&/-]*|\d{4}|\d+(?:st|nd|rd|th))"
_VENUE = re.compile(
    rf"\b(?:at|during)\s+(?:[Tt]he\s+)?({_VENUE_WORD}(?:\s+(?:(?:of|for|and|on|the|&)\s+)*{_VENUE_WORD})*)"
)
_ASIDE = re.compile(r"\s*\([^()]*\)")
_YEAR_OR_ORDINAL = re.compile(r"^(?:\d{4}|\d+(?:st|nd|rd|th))$")
_NOT_VENUES = frozenset({"week", "weeks", "month", "months", "day", "days", "baseline", "year", "years"})
_LINKS = frozenset({"of", "for", "and", "on", "the", "&"})


def venues(text: str) -> frozenset[str]:
    """Return each meeting the text names after "at" or "during", as a comparable name.

    Years, ordinals, "the" and "annual" are left out, and case does not count: "at ACR Convergence
    2026" is "acr convergence". "At Week 24" names no meeting.
    """
    found: set[str] = set()
    for match in _VENUE.finditer(_ASIDE.sub("", text)):
        words = [w.casefold() for w in match.group(1).split() if not _YEAR_OR_ORDINAL.match(w)]
        words = [w for w in words if w not in {"the", "annual"}]
        while words and words[-1] in _LINKS:
            words.pop()
        if words and words[0] not in _NOT_VENUES:
            found.add(" ".join(words))
    return frozenset(found)


_SPAN = re.compile(r"\([^()]*\)|[^\s()]+")
_EDGES = "\"'\u201c\u201d\u2018\u2019.,;:!?"
_JOINED = re.compile(r"\s(?:in\s+combination\s+with|combined\s+with|with|plus)\s|\+", _I)
# A joining word anywhere in the sentence (Opus review of PR #200, finding 2): "and", "in combination
# with", "combined with", "plus", "+", or "with" before a drug-like name.
_JOIN = re.compile(r"\b(?:and|in\s+combination\s+with|combined\s+with|plus)\b|\+", _I)
_WITH = re.compile(r"(?<![\w-])([\w-]+)\s+with\s+([\w][\w\u2013-]*)", _I)
_WITH_WHOM = frozenset(
    {
        "patients",
        "patient",
        "participants",
        "subjects",
        "people",
        "adults",
        "children",
        "individuals",
        "those",
    }
    | {"men", "women", "infants", "adolescents"}
)
_NOT_DRUGS = frozenset(
    {"no", "a", "an", "the", "its", "their", "placebo", "data", "results", "regard", "respect"}
)
# Endings of international nonproprietary names: "pembrolizumab", "osimertinib", "luspatercept" ...
_INN = re.compile(
    r"(?:mab|nib|cept|stat|tide|parin|platin|taxel|rubicin|siran|rsen|fusp|cel|mide|lisib|ciclib|parib|degib|"
    r"zomib|vir|glutide|gliflozin|xaban|kinra|tug|mycin|cillin|azole|tecan|sine|abine)$"
)


def _joined_anywhere(sentence: str) -> bool:
    """Say whether a joining word stands anywhere in the sentence: the drug may be in a combination."""
    if _JOIN.search(sentence):
        return True
    for found in _WITH.finditer(sentence):
        before, after = found.group(1).casefold(), found.group(2)
        if before in _WITH_WHOM or after.casefold() in _NOT_DRUGS or after[0].isdigit():
            continue  # "patients with TED", "with no", "with placebo"
        coded = any(ch.isdigit() for ch in after)
        if coded or after[0].isupper() or _INN.search(after.casefold()):
            return True
    return False


_LONGEST_NAME = 8  # words


def _names_drug(sentence: str, drug: str, same_drug: SameDrug) -> bool:
    """Say whether the sentence names the drug by ADR 0062's rule, and not in a combination it lacks."""
    if not name_key(drug):
        return False
    if not _JOINED.search(drug) and _joined_anywhere(sentence):
        return False  # possibly a combination the entry does not name: another programme (ADR 0062)
    spans = list(_SPAN.finditer(sentence))
    for i, first in enumerate(spans):
        if first.group(0).startswith("("):
            continue
        for last in spans[i : i + _LONGEST_NAME]:
            text = re.sub(r"['\u2019]s$", "", sentence[first.start() : last.end()].strip(_EDGES))
            if drug_names_agree(text, drug, same_drug):
                return True
    return False


_MONTHS = {m.casefold()[:3]: i for i, m in enumerate(calendar.month_name) if m}
_MONTH_DATE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(?:(\d{1,2}),?\s+)?((?:19|20)\d{2})\b"
)
_QUARTER = re.compile(r"\b(first|second|third|fourth)\s+quarter\s+(?:of\s+)?((?:19|20)\d{2})\b", _I)
_SHORT_QUARTER = re.compile(r"\bQ([1-4])\s*['\u2019]?((?:19|20)\d{2})\b")
_HALF = re.compile(r"\b(first|second)\s+half\s+(?:of\s+)?((?:19|20)\d{2})\b", _I)
_SHORT_HALF = re.compile(r"\b([12])H\s*['\u2019]?((?:19|20)?\d{2})\b")
_BARE_YEAR = re.compile(r"(?<![\w-])((?:19|20)\d{2})(?![\w-])")
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4}


def _dates_end(sentence: str) -> list[date]:
    """Return the last day of every date the sentence names: a day, a month, a quarter, a half, a year."""
    ends: list[date] = []
    for m in _MONTH_DATE.finditer(sentence):
        month, year = _MONTHS[m.group(1).casefold()], int(m.group(3))
        day = int(m.group(2)) if m.group(2) else calendar.monthrange(year, month)[1]
        try:
            ends.append(date(year, month, day))
        except ValueError:
            continue
    for m in _QUARTER.finditer(sentence):
        month = 3 * _ORDINALS[m.group(1).casefold()]
        ends.append(date(int(m.group(2)), month, calendar.monthrange(int(m.group(2)), month)[1]))
    for m in _SHORT_QUARTER.finditer(sentence):
        month = 3 * int(m.group(1))
        ends.append(date(int(m.group(2)), month, calendar.monthrange(int(m.group(2)), month)[1]))
    for m in _HALF.finditer(sentence):
        ends.append(
            date(int(m.group(2)), 6, 30)
            if m.group(1).casefold() == "first"
            else date(int(m.group(2)), 12, 31)
        )
    for m in _SHORT_HALF.finditer(sentence):
        year = int(m.group(2)) if len(m.group(2)) == 4 else 2000 + int(m.group(2))
        ends.append(date(year, 6, 30) if m.group(1) == "1" else date(year, 12, 31))
    ends += [date(int(m.group(1)), 12, 31) for m in _BARE_YEAR.finditer(sentence)]
    return ends


# --- Indications: as written and as matched (ADR 0082), against what the sentence names ---

_INDICATION_AT = re.compile(
    r"\b(?:in|for(?:\s+the\s+treatment\s+of)?)\s+(?:(?:adult|pediatric|paediatric|adolescent|elderly)\s+)?"
    r"(?:(?:patients|participants|people|subjects|adults|children|individuals)\s+with\s+)?",
    _I,
)
_INDICATION_STOP = re.compile(
    r"[,.;:(]|\s(?:at|and|or|from|with|on|which|that|who|to|as|by|for|compared|versus|vs|in|following|after|"
    r"during|of|were|was|is|are|has|have)\b",
    _I,
)
_DISEASE_WORD = re.compile(
    r"\b(?:diseases?|syndromes?|disorders?|cancers?|carcinomas?|tumou?rs?|lymphomas?|leuka?emias?|myelomas?|"
    r"sarcomas?|melanomas?|gliomas?|gravis|sclerosis|arthritis|nephritis|nephropathy|hepatitis|dermatitis|"
    r"colitis|fibrosis|failure|deficiency|dystrophy|atrophy|ataxia|ana?emia|porphyria|protoporphyria|lupus|"
    r"psoriasis|asthma|diabetes|obesity|hypertension|hypertriglyceridemia|steatohepatitis|infections?|pain|"
    r"epilepsy|seizures?|migraine|depression|schizophrenia|eczema|urticaria|neuropathy|myopathy|"
    r"cardiomyopathy|myositis|vasculitis|thrombocytopenia|ha?emophilia|alopecia|vitiligo|keratitis|uveitis|"
    r"retinopathy|degeneration|o?edema|pruritus)\b",
    _I,
)
_DISEASE_SHORT = re.compile(r"^(?:[A-Z]{2,6}|Ig[A-Z]{1,3})$")  # "TED", "ALS", "MASH", "IgAN"
_ALIAS = re.compile(r"^\s*\(([^()]{1,40})\)")
_SHORTEST_KNOWN = 6  # letters: a known indication name shorter than this is too common a word to read


def _within(words: tuple[str, ...], part: tuple[str, ...]) -> bool:
    """Say whether `part` stands in `words`, word for word and in order."""
    return bool(part) and any(words[i : i + len(part)] == part for i in range(len(words) - len(part) + 1))


def _stated_indications(sentence: str, studies: frozenset[str]) -> list[tuple[tuple[str, ...], ...]]:
    """Return each disease the sentence names after "in", "for" or "patients with", with its short form.

    A phrase counts as a disease only when it holds a disease word ("gravis", "disease", "cancer") or
    is a short form in capitals ("TED"); "in healthy volunteers" and "in the Phase 2 trial" name none.
    """
    found: list[tuple[tuple[str, ...], ...]] = []
    for at in _INDICATION_AT.finditer(sentence):
        rest = sentence[at.end() :]
        stop = _INDICATION_STOP.search(rest)
        phrase = (rest[: stop.start()] if stop else rest)[:80].strip()
        if not phrase:
            continue
        short = _DISEASE_SHORT.match(phrase) is not None and name_key(phrase) not in studies
        if not (_DISEASE_WORD.search(phrase) or short):
            continue
        alias = _ALIAS.match(rest[stop.start() :]) if stop else None
        found.append((normal_words(phrase), *((normal_words(alias.group(1)),) if alias else ())))
    return found


def _indication_agrees(event: Event, sentence: str) -> bool:
    """Say whether every disease the sentence names is the entry's, as written or as matched.

    An entry that states no indication agrees with any (ADR 0082: one side none). A sentence that
    names none agrees too. A known indication named anywhere in the sentence counts as named.
    """
    mine = [w for w in (normal_words(event.indication), normal_words(event.indication_matched)) if w]
    if not mine:
        return True
    named = _stated_indications(sentence, event.studies)
    words = normal_words(sentence)
    for known in event.known_indications:
        known_words = normal_words(known)
        if sum(len(w) for w in known_words) >= _SHORTEST_KNOWN and _within(words, known_words):
            named.append((known_words,))
    return all(
        any(_within(form, own) or _within(own, form) for form in forms for own in mine) for forms in named
    )


# --- The test of one sentence against one open entry ---


@dataclass(frozen=True)
class Event:
    """An open entry as this rule reads it."""

    catalyst_type: str
    drug: str  # as the claim that created the entry names it; empty when none
    studies: frozenset[str]  # its trials' study names and the studies its title and quote name, as keys
    marks: frozenset[str]  # what its title and quote say of phase, stage, part, cohort, application, region
    venues: frozenset[str]  # for a presentation, the meetings its quotes name
    source: date  # when the source of its current window was published, New York date
    indication: str = ""  # as its creating claim states it; empty when none (Opus review of PR #200, 1)
    indication_matched: str = ""  # the name of the indication record it is matched to; empty when none
    known_indications: frozenset[str] = frozenset()  # every indication record's name, to spot another one


def _never(_a: str, _b: str) -> bool:
    return False


def _fits(event: Event, sentence: str, same_drug: SameDrug) -> bool:
    """Say whether a sentence that says an event of the entry's type happened is about this entry."""
    if not _names_drug(sentence, event.drug, same_drug):
        return False
    named = _named_studies(sentence, event.studies, event.drug, same_drug)
    if named != (named & event.studies) or bool(event.studies) != bool(named):
        return False  # another study, or one named on one side only: another event, or unsure
    if not _marks_agree(event.marks, event_marks(sentence)):
        return False
    if not _indication_agrees(event, sentence):
        return False  # another disease: another event of the drug
    if event.catalyst_type == CONFERENCE and (len(event.venues) != 1 or venues(sentence) != event.venues):
        return False
    return not any(end < event.source for end in _dates_end(sentence))


def sentence_matches(event: Event, text: str, same_drug: SameDrug = _never) -> bool:
    """Say whether any sentence of `text` says that this entry's event happened (see the module text)."""
    return any(_fits(event, s.sentence, same_drug) for s in happened_sentences(text, event.catalyst_type))


# --- The hold: an older release of a happened event never brings it back ---


def _outside(facts: frozenset[str], text: str) -> bool:
    """Say whether the claim names something outside the happened event.

    That is another value of a mark the event states, another study when the event names one, or
    another meeting when it names one.
    """
    marks = {f.removeprefix("mark:") for f in facts if f.startswith("mark:")}
    studies = frozenset(f.removeprefix("study:") for f in facts if f.startswith("study:"))
    meetings = {f.removeprefix("venue:") for f in facts if f.startswith("venue:")}
    drug = next((f.removeprefix("drug:") for f in facts if f.startswith("drug:")), "")
    stated = event_marks(text)
    for kind in {m.split(":", 1)[0] for m in marks}:
        if {m for m in stated if m.startswith(f"{kind}:")} - marks:
            return True
    if studies and _named_studies(text, studies, drug, _never) - studies:
        return True
    return bool(meetings and venues(text) - meetings)


def held_by_happened(candidates: Iterable[LiveCatalyst], text: str) -> bool:
    """Say whether a claim about a happened event is held (ADR 0084): by default, yes.

    `candidates` are the happened events of the claim's company, type, drugs and trials whose
    release is no older than the claim's source (`LiveIndex.happened_before`); `text` is the claim's
    quote and its proposed title. It goes through only when, for every candidate, it names something
    outside that event.
    """
    return any(not _outside(c.facts, text) for c in candidates)


# --- On the database ---


@dataclass(frozen=True)
class _Open:
    live: LiveCatalyst
    event: Event
    kind: str  # the type, or `interim_data` for a topline readout of interim data


@dataclass(frozen=True)
class Resolution:
    """One open entry a stored release says happened, and the sentence that says so."""

    entry: _Open
    document: Any  # its stored release
    statement: Statement  # placed in the stored copy's text, as every claim's quote is
    marks: frozenset[str]

    @property
    def kind(self) -> str:
        """The entry's kind of event, as the dry run counts it."""
        return self.entry.kind


@dataclass(frozen=True)
class Sweep:
    """What one pass found: how many open entries it read, and those it resolves."""

    read: int
    found: list[Resolution]

    def counts(self) -> dict[str, Any]:
        """Return the counts by kind of event; no names or quotes."""
        by_kind = Counter(r.kind for r in self.found)
        return {
            "open_entries_read": self.read,
            "would_resolve": dict(sorted(by_kind.items())),
            "total": len(self.found),
        }


@dataclass
class _Facts:
    drug: dict[UUID, str]
    title: dict[UUID, str]
    creating: dict[UUID, str]
    quotes: defaultdict[UUID, list[str]]
    studies: defaultdict[UUID, set[str]]
    indication: dict[UUID, str]  # as the creating claim states it


def _facts(session: Session, ids: Sequence[UUID]) -> _Facts:
    change, claim = TABLES[CatalystChange], TABLES[Claim]
    facts = _Facts({}, {}, {}, defaultdict(list), defaultdict(set), {})
    rows = session.execute(
        select(change.c.catalyst_id, change.c.field, claim.c.value, claim.c.quote)
        .join(claim, claim.c.id == change.c.claim_id)
        .where(change.c.catalyst_id.in_(ids), claim.c.agent == ROLE)
        .order_by(change.c.learned_at, change.c.id)
    )
    for row in rows:
        if row.quote not in facts.quotes[row.catalyst_id]:
            facts.quotes[row.catalyst_id].append(row.quote)
        if row.field == CatalystField.TITLE.value:  # set once, by the claim that created it
            stated = claim_value(row.value)
            drug, title, indication = stated.get("drug"), stated.get("title"), stated.get("indication")
            facts.drug[row.catalyst_id] = drug if isinstance(drug, str) else ""
            facts.title[row.catalyst_id] = title if isinstance(title, str) else ""
            facts.indication[row.catalyst_id] = indication if isinstance(indication, str) else ""
            facts.creating[row.catalyst_id] = row.quote
    link, trial = TABLES[CatalystTrial], TABLES[Trial]
    for row in session.execute(
        select(link.c.catalyst_id, trial.c.study_name)
        .join(trial, trial.c.id == link.c.trial_id)
        .where(link.c.catalyst_id.in_(ids))
    ):
        if row.study_name and name_key(row.study_name):
            facts.studies[row.catalyst_id].add(name_key(row.study_name))
    return facts


_STARTS = re.compile(r"\b(?:initiat\w*|begin\w*|began|start\w*|commenc\w*)\b", _I)


def _open_entries(session: Session) -> list[_Open]:
    """Every open entry of the six types, with a drug and its creating claim, as this rule reads it."""
    live = [
        c for c in load_live(session).catalysts if c.key.catalyst_type in TYPES and c.row.status.value in OPEN
    ]
    if not live:
        return []
    facts = _facts(session, [c.row.id for c in live])
    table = TABLES[Indication]
    indications: dict[UUID, str] = {
        row.id: row.name for row in session.execute(select(table.c.id, table.c.name))
    }
    known = frozenset(indications.values())
    entries: list[_Open] = []
    for c in live:
        catalyst_id = c.row.id
        drug, title = facts.drug.get(catalyst_id, ""), facts.title.get(catalyst_id, "")
        creating = facts.creating.get(catalyst_id)
        if creating is None or not name_key(drug):
            continue  # not created by an extractor claim, or no drug: never resolved
        if c.key.catalyst_type == SUBMISSION and _STARTS.search(f"{title}\n{creating}"):
            continue  # the start of a (rolling) submission: a completion sentence is not its event
        own = f"{title}\n{creating}"
        studies = frozenset(facts.studies[catalyst_id]) | frozenset(
            key for key, name in _studies(own).items() if not drug_names_agree(name, drug)
        )
        meetings = frozenset[str]().union(*(venues(q) for q in [title, *facts.quotes[catalyst_id]]))
        marks = event_marks(own)
        event = Event(
            catalyst_type=c.key.catalyst_type,
            drug=drug,
            studies=studies,
            marks=marks,
            venues=meetings,
            source=c.source.published_at.astimezone(NEW_YORK).date(),
            indication=facts.indication.get(catalyst_id, ""),
            indication_matched=indications.get(c.row.indication_id, "") if c.row.indication_id else "",
            known_indications=known,
        )
        kind = INTERIM if c.key.catalyst_type == TOPLINE and "stage:interim" in marks else c.key.catalyst_type
        entries.append(_Open(c, event, kind))
    return entries


def _documents(session: Session, earliest: Mapping[UUID, datetime]) -> list[Any]:
    """Return the companies' stored releases published after their earliest open entry's source."""
    link, document = TABLES[CompanyDocument], TABLES[SourceDocument]
    after = or_(*(and_(link.c.company_id == c, document.c.published_at > at) for c, at in earliest.items()))
    query = (
        select(
            link.c.company_id,
            document.c.id,
            document.c.url,
            document.c.document_type,
            document.c.published_at,
            document.c.snapshot_key,
            document.c.sha256,
            document.c.content_type,
        )
        .join(document, document.c.id == link.c.source_document_id)
        .where(after, document.c.document_type.like(RELEASES), document.c.copy_deleted_at.is_(None))
        .order_by(document.c.published_at, document.c.id)
    )
    return list(session.execute(query))


def _copy(store: SnapshotStore, row: Any) -> tuple[str, str] | None:
    """Return the release's visible text before its boilerplate, and its stored text; None if unreadable."""
    if row.content_type.split(";")[0].strip().lower() not in TEXT_TYPES or row.snapshot_key != snapshot_key(
        row.sha256
    ):
        return None
    try:
        content = store.get(row.snapshot_key)
        visible, text = visible_text(content, row.content_type), document_text(content, row.content_type)
    except (SnapshotStoreError, ValueError):
        return None  # an unreadable copy resolves nothing; the snapshot checks report it
    boilerplate = _BOILERPLATE.search(visible)
    return (visible[: boilerplate.start()] if boilerplate else visible), text


def _placed(copy: tuple[str, str], catalyst_type: str) -> list[Statement]:
    """Return each statement of this type in the visible body, placed in the stored text."""
    body, text = copy
    placed: list[Statement] = []
    for statement in happened_sentences(body, catalyst_type):
        span = find_quote(text, statement.sentence)
        if span is None or invisible_characters(span.quote):
            continue
        at = _statement_at(span.quote, catalyst_type)  # the stored text may space it otherwise
        if at is not None:
            placed.append(Statement(span.start, span.end, span.quote, at))
    return placed


def find_happened(session: Session, store: SnapshotStore) -> Sweep:
    """Find every open entry a later stored release of its company says happened; write nothing."""
    entries = _open_entries(session)
    if not entries:
        return Sweep(0, [])
    by_company: defaultdict[UUID, list[_Open]] = defaultdict(list)
    for entry in entries:
        by_company[entry.live.key.company_id].append(entry)
    earliest = {
        company: min(e.live.source.published_at for e in group) for company, group in by_company.items()
    }
    references = load_reference_data(session)
    rules: dict[UUID, Callable[[str, str], bool]] = {c: same_drug_rule(references, c) for c in by_company}
    copies: dict[UUID, tuple[str, str] | None] = {}
    done: dict[UUID, Resolution] = {}
    for row in _documents(session, earliest):
        waiting = [
            e
            for e in by_company[row.company_id]
            if e.live.row.id not in done and row.published_at > e.live.source.published_at
        ]
        if not waiting:
            continue
        if row.id not in copies:
            copies[row.id] = _copy(store, row)
        copy = copies[row.id]
        if copy is None:
            continue
        same_drug = rules[row.company_id]
        for catalyst_type in sorted({e.live.key.catalyst_type for e in waiting}):
            of_type = [e for e in waiting if e.live.key.catalyst_type == catalyst_type]
            for statement in _placed(copy, catalyst_type):
                fit = [
                    e
                    for e in of_type
                    if e.live.row.id not in done and _fits(e.event, statement.sentence, same_drug)
                ]
                if len(fit) != 1:
                    continue  # no entry, or two this sentence fits alike: unsure
                entry = fit[0]
                done[entry.live.row.id] = Resolution(entry, row, statement, event_marks(statement.sentence))
    return Sweep(len(entries), sorted(done.values(), key=lambda r: (r.kind, str(r.entry.live.row.id))))


def _resolve(session: Session, found: Resolution, at: datetime) -> None:
    live, event, row = found.entry.live, found.entry.event, found.document
    value: dict[str, JsonValue] = {
        "status": CatalystStatus.RESOLVED.value,
        "event": "event_happened",
        "kind": found.kind,
        "catalyst_type": event.catalyst_type,
        "drug": event.drug,
        # What the event names, so the writer holds an older claim naming only these (ADR 0084).
        "marks": list[JsonValue](sorted(event.marks | found.marks)),
        "studies": list[JsonValue](sorted(event.studies)),
        "venues": list[JsonValue](sorted(event.venues)),
        "document_type": str(row.document_type),
        "text_version": TEXT_VERSION,
        "rule_version": RULE_VERSION,
    }
    claim = Claim(
        source_document_id=row.id,
        subject_type=ClaimSubject.CATALYST,
        subject_id=live.row.id,
        field=f"{FIELD_PREFIX}{live.row.id}",
        value=value,
        quote=found.statement.sentence,
        quote_start=found.statement.start,
        quote_end=found.statement.end,
        agent=EVENT_RESOLVER,
        prompt_id=PROMPT_ID,
        prompt_version=RULE_VERSION,
        provider=PROVIDER,
        model=MODEL,
        extracted_at=at,
    )
    table = TABLES[Claim]
    session.execute(insert(table).values(**claim.model_dump()).on_conflict_do_nothing())
    claim_id = session.execute(
        select(table.c.id).where(
            table.c.source_document_id == claim.source_document_id,
            table.c.field == claim.field,
            table.c.quote_start == claim.quote_start,
            table.c.quote_end == claim.quote_end,
            table.c.agent == claim.agent,
            table.c.prompt_id == claim.prompt_id,
            table.c.prompt_version == claim.prompt_version,
            table.c.model == claim.model,
        )
    ).scalar_one()
    change = CatalystChange(
        catalyst_id=live.row.id,
        field=CatalystField.STATUS,
        old_value=live.row.status.value,
        new_value=CatalystStatus.RESOLVED.value,
        claim_id=claim_id,
        learned_at=max(at, live.last_learned + timedelta(microseconds=1)),
    )
    catalyst = TABLES[Catalyst]
    session.execute(
        update(catalyst)
        .where(catalyst.c.id == live.row.id, catalyst.c.status.in_(OPEN))
        .values(status=CatalystStatus.RESOLVED.value)
    )
    session.execute(insert(TABLES[CatalystChange]).values(**change.model_dump()))
    log_event(
        _log,
        "event_happened",
        catalyst_id=str(live.row.id),
        claim_id=str(claim_id),
        source_document_id=str(row.id),
        kind=found.kind,
    )


def resolve_happened(session: Session, store: SnapshotStore, at: datetime) -> int:
    """Resolve every open entry a later stored release of its company says happened; return how many.

    Runs inside the writer's transaction and lock, beside `close_deals`.
    """
    sweep = find_happened(session, store)
    for found in sweep.found:
        _resolve(session, found, at)
    return len(sweep.found)


def sample_rows(session: Session, sweep: Sweep, size: int = SAMPLE_SIZE) -> list[dict[str, JsonValue]]:
    """Return up to `size` of the entries a sweep would resolve, taken in turn from each kind, with quotes.

    These name companies and quote releases: they leave a job only sealed (ADR 0034).
    """
    by_kind: defaultdict[str, list[Resolution]] = defaultdict(list)
    for found in sweep.found:
        by_kind[found.kind].append(found)
    chosen: list[Resolution] = []
    while len(chosen) < size and any(by_kind.values()):
        for kind in sorted(by_kind):
            if by_kind[kind] and len(chosen) < size:
                chosen.append(by_kind[kind].pop(0))
    companies = {r.entry.live.key.company_id for r in chosen}
    company = TABLES[Company]
    names: dict[UUID, str] = {
        row.id: row.display_name or row.name
        for row in session.execute(
            select(company.c.id, company.c.name, company.c.display_name).where(company.c.id.in_(companies))
        )
    }
    return [
        {
            "catalyst_id": str(r.entry.live.row.id),
            "kind": r.kind,
            "company": names.get(r.entry.live.key.company_id, ""),
            "title": r.entry.live.row.title,
            "window": f"{r.entry.live.row.window_start} to {r.entry.live.row.window_end}",
            "window_source_published": r.entry.live.source.published_at.isoformat(),
            "quote": r.statement.sentence,
            "document_url": str(r.document.url),
            "document_published": r.document.published_at.isoformat(),
        }
        for r in chosen
    ]
