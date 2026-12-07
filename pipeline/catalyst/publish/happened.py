"""Candidates for reviewed withdrawal: entries a later company release may say happened (ADR 0084).

The extractor reads forward-looking statements only, so a release saying "announced positive
topline results" or "completed enrollment" never makes a claim that updates the entry whose
"topline data in 2H 2026" window it fulfils; the entry stays listed as upcoming. This plain code
finds such entries for a person to check. It never writes: the writer does not run it, and nothing
it finds is resolved or held automatically. A person (or a reviewer) reads each candidate, and the
confirmed ones go on the reviewed withdrawal list (ADR 0070). Automatic resolving by word rules was
tried and rejected after two Opus review rounds of PR #200; a model-based outcome reader may come
later.

For each open entry of six kinds (topline and interim readouts, enrollment completion, regulatory
submissions, regulatory acceptance, conference presentations) that names a drug, it reads the
company's own releases (8-K Exhibit 99) published after the source of the entry's window, outside
any "About ..." or forward-looking section, and lists each visible sentence that:
- says, in the past or perfect tense, that an event of the entry's type happened, with no future or
  conditional word ("expects", "plans", "will", "if") and no denial or history word before it;
- names the entry's drug, by ADR 0062's name rule;
- does not plainly contradict the entry: another study when both name one, another value of a mark
  both state (Phase 1 against Phase 2, Part A against Part B, 12-week against 52-week, an IND
  against an NDA), another region the entry states, another meeting both name, or a date before the
  entry's own source.
Anything less sure is listed with flags for the reader: combination wording, another disease, a
study, mark or meeting named on one side only. False positives are fine; every candidate is read.
"""

from __future__ import annotations

import calendar
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from catalyst.db.tables import TABLES
from catalyst.extract.agent import ROLE
from catalyst.extract.injection import invisible_characters
from catalyst.extract.run import NEW_YORK, TEXT_TYPES
from catalyst.extract.strict_text import visible_text
from catalyst.extract.text import document_text, find_quote
from catalyst.mesh import normal_words
from catalyst.publish.duplicates import title_marks
from catalyst.publish.live import LiveCatalyst, claim_value, load_live
from catalyst.references import load_reference_data
from catalyst.schemas import (
    CatalystChange,
    CatalystField,
    CatalystStatus,
    CatalystTrial,
    CatalystType,
    Claim,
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
    "Candidate",
    "Event",
    "Sweep",
    "candidate_flags",
    "candidate_rows",
    "event_marks",
    "find_happened",
    "happened_sentences",
    "sentence_matches",
    "study_names",
    "venues",
]

RELEASES = "8-K EX-99%"  # every Exhibit 99 of an 8-K: the company's own releases filed with the SEC
OPEN = (CatalystStatus.UPCOMING.value, CatalystStatus.SLIPPED.value)
INTERIM = "interim_data"  # a topline readout entry whose stage is interim, counted on its own
SENTENCES_PER_ENTRY = 3  # at most this many candidate sentences are listed for one entry

TOPLINE = CatalystType.TOPLINE_READOUT.value
ENROLLMENT = CatalystType.ENROLLMENT_COMPLETION.value
SUBMISSION = CatalystType.REGULATORY_SUBMISSION.value
ACCEPTANCE = CatalystType.REGULATORY_ACCEPTANCE.value
CONFERENCE = CatalystType.CONFERENCE_PRESENTATION.value
TYPES = (TOPLINE, ENROLLMENT, SUBMISSION, ACCEPTANCE, CONFERENCE)

# Sentences are cut as ADR 0080 cuts them: lines, then sentence ends not after an abbreviation.
_END = re.compile(r"[.!?](?=\s+[A-Z])|;(?=\s|$)")
_ABBREVIATION_WORDS = (
    "inc corp co ltd plc llc lp fla calif mass n.y u.s u.k jan feb mar apr jun jul aug sep sept oct nov dec "
    "no nos mr ms mrs dr st vs e.g i.e approx"
)
_ABBREVIATIONS = frozenset(_ABBREVIATION_WORDS.split())


def _sentence_spans(text: str) -> Iterable[tuple[int, int]]:
    for line in re.finditer(r"[^\n]+", text):
        start = line.start()
        for end in _END.finditer(line.group(0)):
            words = line.group(0)[: end.start()].split()
            last = words[-1].strip("(),\"'\u201c\u201d\u2018\u2019").casefold() if words else ""
            if end.group(0) == "." and (last in _ABBREVIATIONS or (len(last) == 1 and last.isalpha())):
                continue
            yield start, line.start() + end.end()
            start = line.start() + end.end()
        yield start, line.end()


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
    for start, end in _sentence_spans(text):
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
# dose-escalation portion", "the low-dose arm", "the 300 mg dose", "the Japanese cohort").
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
        ("dose", r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|\u00b5g|ug|g|mg/kg|mg/m2)\b"),
        ("group", r"(?-i:\b[A-Z][a-z]+)\s+(?:cohort|patients|population|subgroup)\b"),
    )
)
_KINDS_OF_MARK = ("phase", "stage", "part", "cohort", "app", "time", "subset")


def event_marks(text: str) -> frozenset[str]:
    """Return what the text says of phase, stage, part, cohort, time point, application and region.

    ADR 0082's `title_marks`, plus "part:b", "cohort:2", a time point ("time:12w", "time:24w" for
    "Week 24"), a part of a study ("subset:initial", "subset:first", "subset:dose" for "300 mg",
    "subset:group" for "the Japanese cohort" ...) and the application ("app:bla"); an NDA, BLA or
    their supplements also say `region:us` and an MAA `region:eu`, however they are written.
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


def _of_kind(marks: Iterable[str], kind: str) -> set[str]:
    return {m for m in marks if m.startswith(f"{kind}:")}


def _mark_findings(entry: frozenset[str], sentence: frozenset[str]) -> tuple[bool, list[str]]:
    """Return whether the marks contradict (both sides state a kind, with other values), and flags.

    A kind stated on one side only is a flag: "the release names subset:dose, the entry does not".
    The entry's region is a contradiction only when the entry states one.
    """
    flags: list[str] = []
    for kind in _KINDS_OF_MARK:
        mine, theirs = _of_kind(entry, kind), _of_kind(sentence, kind)
        if mine and theirs and mine != theirs:
            return True, []
        if theirs and not mine:
            flags.append(f"the release names {', '.join(sorted(theirs))}; the entry does not")
        elif mine and not theirs:
            flags.append(f"the entry names {', '.join(sorted(mine))}; the release does not")
    regions = _of_kind(entry, "region")
    if regions and _of_kind(sentence, "region") and regions != _of_kind(sentence, "region"):
        return True, []
    return False, flags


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
_LONGEST_NAME = 8  # words


def _names_drug(sentence: str, drug: str, same_drug: SameDrug) -> bool:
    """Say whether the sentence names the drug by ADR 0062's rule."""
    if not name_key(drug):
        return False
    spans = list(_SPAN.finditer(sentence))
    for i, first in enumerate(spans):
        if first.group(0).startswith("("):
            continue
        for last in spans[i : i + _LONGEST_NAME]:
            text = re.sub(r"['\u2019]s$", "", sentence[first.start() : last.end()].strip(_EDGES))
            if drug_names_agree(text, drug, same_drug):
                return True
    return False


# Words that may join the drug to another treatment: a flag for the reader, never a refusal.
_COMBINED = re.compile(
    r"\b(?:in\s+combination\s+with|combined\s+with|plus|added\s+to|add-on|on\s+top\s+of|background\s+"
    r"(?:therapy|treatment)|standard\s+of\s+care|chemotherapy|inhibitors?|regimen|co-administered|"
    r"coadministered)\b|\+",
    _I,
)
_JOINED_TO = re.compile(r"(?<![\w-])([\w-]+)\s+(?:and|with)\s+(?:an?\s+)?([\w][\w\u2013/-]*)", _I)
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
_NOT_DRUGS = frozenset({"no", "the", "its", "their", "placebo", "data", "results", "regard", "respect"})
# Endings of international nonproprietary names: "pembrolizumab", "osimertinib", "luspatercept" ...
_INN = re.compile(
    r"(?:mab|nib|cept|stat|tide|parin|platin|taxel|rubicin|siran|rsen|fusp|cel|mide|lisib|ciclib|parib|degib|"
    r"zomib|vir|glutide|gliflozin|xaban|kinra|tug|mycin|cillin|azole|tecan|sine|abine)$"
)
_SHORT_FORM = re.compile(r"^[A-Z]{2,6}$")  # "XLP", "TED": a disease or a study, not a drug


def _combination_words(sentence: str) -> bool:
    """Say whether the sentence may join the drug to another treatment (for a single-drug entry)."""
    if _COMBINED.search(sentence):
        return True
    for found in _JOINED_TO.finditer(sentence):
        before, after = found.group(1).casefold(), found.group(2)
        if before in _WITH_WHOM or after.casefold() in _NOT_DRUGS or after[0].isdigit():
            continue  # "patients with TED", "with placebo"
        if _SHORT_FORM.match(after):
            continue  # "EPP and XLP": two diseases
        if any(ch.isdigit() for ch in after) or after[0].isupper() or _INN.search(after.casefold()):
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
        first = m.group(1).casefold() == "first"
        ends.append(date(int(m.group(2)), 6, 30) if first else date(int(m.group(2)), 12, 31))
    for m in _SHORT_HALF.finditer(sentence):
        year = int(m.group(2)) if len(m.group(2)) == 4 else 2000 + int(m.group(2))
        ends.append(date(year, 6, 30) if m.group(1) == "1" else date(year, 12, 31))
    ends += [date(int(m.group(1)), 12, 31) for m in _BARE_YEAR.finditer(sentence)]
    return ends


# --- Indications: a disease the release names that may not be the entry's (a flag) ---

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
# What follows "in" and is plainly not a disease: "in healthy volunteers", "in the trial", "in 2026".
_NOT_DISEASE = re.compile(
    r"^(?:the|a|an|its|our|their|this|that|these|each|both|all|healthy|patients?|participants?|subjects?|"
    r"people|adults?|children|addition|line|order|total|part|cohort|phase|week|month|year|q[1-4]|\d|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|combination|collaboration|partnership)",
    _I,
)
_ALIAS = re.compile(r"^\s*\(([^()]{1,40})\)")
_SHORTEST_KNOWN = 6  # letters: a known indication name shorter than this is too common a word to read


def _within(words: tuple[str, ...], part: tuple[str, ...]) -> bool:
    """Say whether `part` stands in `words`, word for word and in order."""
    return bool(part) and any(words[i : i + len(part)] == part for i in range(len(words) - len(part) + 1))


def _initials(words: tuple[str, ...]) -> tuple[str, ...]:
    """Return a disease's short form from its words: "thyroid eye disease" is ("ted",)."""
    return ("".join(w[0] for w in words),) if len(words) > 1 else ()


def _stated_diseases(sentence: str, studies: frozenset[str]) -> list[tuple[tuple[str, ...], ...]]:
    """Return each phrase the sentence names after "in", "for" or "patients with", with its short form.

    Read broadly, since a person checks every candidate: anything but plainly not a disease.
    """
    found: list[tuple[tuple[str, ...], ...]] = []
    for at in _INDICATION_AT.finditer(sentence):
        rest = sentence[at.end() :]
        stop = _INDICATION_STOP.search(rest)
        phrase = (rest[: stop.start()] if stop else rest)[:80].strip()
        if not phrase or _NOT_DISEASE.match(phrase) or name_key(phrase) in studies:
            continue
        alias = _ALIAS.match(rest[stop.start() :]) if stop else None
        found.append((normal_words(phrase), *((normal_words(alias.group(1)),) if alias else ())))
    return found


def _same_disease(forms: Sequence[tuple[str, ...]], mine: Sequence[tuple[str, ...]]) -> bool:
    """Say whether a named disease is the entry's: one holding the other, or one the other's short form."""
    for form in forms:
        for own in mine:
            if _within(form, own) or _within(own, form) or form == _initials(own) or own == _initials(form):
                return True
    return False


def _another_disease(event: Event, sentence: str) -> bool:
    """Say whether the release names a disease that may not be the entry's, as written or as matched."""
    mine = [w for w in (normal_words(event.indication), normal_words(event.indication_matched)) if w]
    if not mine:
        return False  # the entry states none: one side none (ADR 0082)
    named = _stated_diseases(sentence, event.studies)
    words = normal_words(sentence)
    for known in event.known_indications:
        known_words = normal_words(known)
        if sum(len(w) for w in known_words) >= _SHORTEST_KNOWN and _within(words, known_words):
            named.append((known_words,))
    return not all(_same_disease(forms, mine) for forms in named)


# --- The test of one sentence against one open entry ---


@dataclass(frozen=True)
class Event:
    """An open entry as this rule reads it."""

    catalyst_type: str
    drug: str  # as the claim that created the entry names it; empty when none
    studies: frozenset[str]  # its trials' study names and the studies its title and quote name, as keys
    marks: frozenset[str]  # what its title and quote say of phase, stage, part, time point, application ...
    venues: frozenset[str]  # for a presentation, the meetings its quotes name
    source: date  # when the source of its current window was published, New York date
    indication: str = ""  # as its creating claim states it; empty when none
    indication_matched: str = ""  # the name of the indication record it is matched to; empty when none
    known_indications: frozenset[str] = frozenset()  # every indication record's name, to spot another one


def _never(_a: str, _b: str) -> bool:
    return False


def _study_findings(event: Event, sentence: str, same_drug: SameDrug) -> list[str] | None:
    """Return None for another study both name, else the flags: a study named on one side only."""
    named = _named_studies(sentence, event.studies, event.drug, same_drug)
    if event.studies and named and not named & event.studies:
        return None
    if extra := sorted(named - event.studies):
        return [f"the release names a study the entry does not: {', '.join(extra)}"]
    return ["the release does not name the entry's study"] if event.studies and not named else []


def _meeting_findings(event: Event, sentence: str) -> list[str] | None:
    """For a presentation: None for another meeting both name, else a flag when either names none."""
    if event.catalyst_type != CONFERENCE:
        return []
    named = venues(sentence)
    if event.venues and named and not named & event.venues:
        return None
    return [] if event.venues and named else ["the meeting is named on one side only, or on neither"]


def _judge(event: Event, sentence: str, same_drug: SameDrug) -> list[str] | None:
    """Return the flags for a past-tense sentence of the entry's type, or None when it is no candidate.

    No candidate: the drug is not named, or the sentence plainly contradicts the entry (another
    study both name, another value of a mark both state, another region the entry states, another
    meeting both name, a date before the entry's source).
    """
    if not _names_drug(sentence, event.drug, same_drug):
        return None
    if any(end < event.source for end in _dates_end(sentence)):
        return None
    study_flags = _study_findings(event, sentence, same_drug)
    contradicts, mark_flags = _mark_findings(event.marks, event_marks(sentence))
    meeting_flags = _meeting_findings(event, sentence)
    if study_flags is None or contradicts or meeting_flags is None:
        return None
    flags = [*study_flags, *mark_flags, *meeting_flags]
    if not _JOINED.search(event.drug) and _combination_words(sentence):
        flags.append("the release may give the drug with another treatment")
    if _another_disease(event, sentence):
        flags.append("the release may name another disease")
    return flags


def candidate_flags(event: Event, text: str, same_drug: SameDrug = _never) -> list[list[str]]:
    """Return the flags of each candidate sentence of `text` for this entry; empty when there is none."""
    found: list[list[str]] = []
    for statement in happened_sentences(text, event.catalyst_type):
        flags = _judge(event, statement.sentence, same_drug)
        if flags is not None:
            found.append(flags)
    return found


def sentence_matches(event: Event, text: str, same_drug: SameDrug = _never) -> bool:
    """Say whether a sentence of `text` is a candidate for this entry with no flag at all."""
    return any(not flags for flags in candidate_flags(event, text, same_drug))


# --- On the database ---


@dataclass(frozen=True)
class _Open:
    live: LiveCatalyst
    event: Event
    kind: str  # the type, or `interim_data` for a topline readout of interim data
    claims: tuple[UUID, ...]  # the extractor claims its history cites, oldest first


@dataclass(frozen=True)
class Candidate:
    """One open entry, and a sentence of a later stored release that may say its event happened."""

    entry: _Open
    document: Any  # its stored release
    statement: Statement  # placed in the stored copy's text, word for word
    flags: tuple[str, ...]

    @property
    def kind(self) -> str:
        """The entry's kind of event, as the report counts it."""
        return self.entry.kind


@dataclass(frozen=True)
class Sweep:
    """What one pass found: how many open entries it read, and the candidates."""

    read: int
    found: list[Candidate] = field(default_factory=list[Candidate])

    def counts(self) -> dict[str, Any]:
        """Return the counts by kind of event; no names or quotes."""
        entries: dict[str, set[UUID]] = defaultdict(set)
        clean: set[UUID] = set()
        for c in self.found:
            entries[c.kind].add(c.entry.live.row.id)
            if not c.flags:
                clean.add(c.entry.live.row.id)
        return {
            "open_entries_read": self.read,
            "entries_with_candidates": dict(sorted((k, len(v)) for k, v in entries.items())),
            "entries_total": sum(len(v) for v in entries.values()),
            "entries_with_an_unflagged_sentence": len(clean),
            "candidate_sentences": len(self.found),
            "flags": dict(sorted(Counter(_flag_kind(f) for c in self.found for f in c.flags).items())),
        }


def _flag_kind(flag: str) -> str:
    """Return a flag without its names, for counting: no names leave the job in plain text."""
    if flag.startswith(("the release names ", "the entry names ")) and "; the " in flag:
        return "a mark is named on one side only"
    return flag.split(":")[0]


@dataclass
class _Facts:
    drug: dict[UUID, str]
    title: dict[UUID, str]
    creating: dict[UUID, str]
    quotes: defaultdict[UUID, list[str]]
    studies: defaultdict[UUID, set[str]]
    indication: dict[UUID, str]  # as the creating claim states it
    claims: defaultdict[UUID, list[UUID]]


def _facts(session: Session, ids: Sequence[UUID]) -> _Facts:
    change, claim = TABLES[CatalystChange], TABLES[Claim]
    facts = _Facts({}, {}, {}, defaultdict(list), defaultdict(set), {}, defaultdict(list))
    rows = session.execute(
        select(change.c.catalyst_id, change.c.field, change.c.claim_id, claim.c.value, claim.c.quote)
        .join(claim, claim.c.id == change.c.claim_id)
        .where(change.c.catalyst_id.in_(ids), claim.c.agent == ROLE)
        .order_by(change.c.learned_at, change.c.id)
    )
    for row in rows:
        if row.claim_id not in facts.claims[row.catalyst_id]:
            facts.claims[row.catalyst_id].append(row.claim_id)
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


def _open_entries(session: Session) -> list[_Open]:
    """Every open entry of the six types, with a drug and its creating claim, as this rule reads it."""
    live = [
        c for c in load_live(session).catalysts if c.key.catalyst_type in TYPES and c.row.status.value in OPEN
    ]
    if not live:
        return []
    facts = _facts(session, [c.row.id for c in live])
    table = TABLES[Indication]
    names: dict[UUID, str] = {row.id: row.name for row in session.execute(select(table.c.id, table.c.name))}
    known = frozenset(names.values())
    entries: list[_Open] = []
    for c in live:
        catalyst_id = c.row.id
        drug, title = facts.drug.get(catalyst_id, ""), facts.title.get(catalyst_id, "")
        creating = facts.creating.get(catalyst_id)
        if creating is None or not name_key(drug):
            continue  # not created by an extractor claim, or no drug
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
            indication_matched=names.get(c.row.indication_id, "") if c.row.indication_id else "",
            known_indications=known,
        )
        kind = INTERIM if c.key.catalyst_type == TOPLINE and "stage:interim" in marks else c.key.catalyst_type
        entries.append(_Open(c, event, kind, tuple(facts.claims[catalyst_id])))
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
        return None  # an unreadable copy gives no candidate; the snapshot checks report it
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


def _read_release(
    row: Any,
    copy: tuple[str, str],
    waiting: Sequence[_Open],
    same_drug: SameDrug,
    found: defaultdict[UUID, list[Candidate]],
) -> None:
    """Add each candidate sentence of one release for the entries waiting on it."""
    for catalyst_type in sorted({e.live.key.catalyst_type for e in waiting}):
        for statement in _placed(copy, catalyst_type):
            for entry in waiting:
                full = len(found[entry.live.row.id]) >= SENTENCES_PER_ENTRY
                if entry.live.key.catalyst_type != catalyst_type or full:
                    continue
                flags = _judge(entry.event, statement.sentence, same_drug)
                if flags is not None:
                    found[entry.live.row.id].append(Candidate(entry, row, statement, tuple(flags)))


def find_happened(session: Session, store: SnapshotStore) -> Sweep:
    """List every open entry a later stored release of its company may say happened; write nothing."""
    entries = _open_entries(session)
    if not entries:
        return Sweep(0)
    by_company: defaultdict[UUID, list[_Open]] = defaultdict(list)
    for entry in entries:
        by_company[entry.live.key.company_id].append(entry)
    earliest = {
        company: min(e.live.source.published_at for e in group) for company, group in by_company.items()
    }
    references = load_reference_data(session)
    rules: dict[UUID, Callable[[str, str], bool]] = {c: same_drug_rule(references, c) for c in by_company}
    copies: dict[UUID, tuple[str, str] | None] = {}
    found: defaultdict[UUID, list[Candidate]] = defaultdict(list)
    for row in _documents(session, earliest):
        waiting = [
            e
            for e in by_company[row.company_id]
            if len(found[e.live.row.id]) < SENTENCES_PER_ENTRY
            and row.published_at > e.live.source.published_at
        ]
        if not waiting:
            continue
        if row.id not in copies:
            copies[row.id] = _copy(store, row)
        copy = copies[row.id]
        if copy is None:
            continue
        _read_release(row, copy, waiting, rules[row.company_id], found)
    listed = [c for group in found.values() for c in group]
    return Sweep(len(entries), sorted(listed, key=lambda c: (c.kind, len(c.flags), str(c.entry.live.row.id))))


def candidate_rows(session: Session, sweep: Sweep) -> list[dict[str, JsonValue]]:
    """Return every candidate as a row a person reads: the entry, its claims, the sentence, the release.

    These name companies and quote releases: they leave a job only sealed (ADR 0034). A confirmed
    candidate goes on the reviewed withdrawal list by its claim IDs (ADR 0070).
    """
    company = TABLES[Company]
    ids = {c.entry.live.key.company_id for c in sweep.found}
    names: dict[UUID, str] = {
        row.id: row.display_name or row.name
        for row in session.execute(
            select(company.c.id, company.c.name, company.c.display_name).where(company.c.id.in_(ids))
        )
    }
    return [
        {
            "catalyst_id": str(c.entry.live.row.id),
            "kind": c.kind,
            "company": names.get(c.entry.live.key.company_id, ""),
            "title": c.entry.live.row.title,
            "window": f"{c.entry.live.row.window_start} to {c.entry.live.row.window_end}",
            "window_source_published": c.entry.live.source.published_at.isoformat(),
            "claim_ids": [str(claim) for claim in c.entry.claims],
            "quote": c.statement.sentence,
            "document_url": str(c.document.url),
            "document_published": c.document.published_at.isoformat(),
            "flags": list[JsonValue](c.flags),
        }
        for c in sweep.found
    ]
