# 0084 — A later company release that says the event happened resolves the open entry

- **Status:** accepted
- **Date:** 2026-12-07
- **Roadmap item:** none; a root-cause fix after the pre-publication reviews of the 30 November issue
- **Amends:** ADR 0018 part 5b (the writer may now resolve these entries, from plain code only) and ADR 0080 (its rule, generalised beyond mergers; its hold, given to these events)

## Context

The pre-publication reviews of the 30 November issue found about 25 published catalysts whose event had already happened, all still listed as upcoming. Many rest on May to August filings with half-year windows ("topline data in 2H 2026"). Typical cases:

| Kind | Cases |
| --- | --- |
| Topline or interim data already reported | Viridian VRDN-008, Disc APOLLO, Monte Rosa GFORCE-1, Janux JANX011, Acumen ALTITUDE-AD |
| Enrollment completed | Coya ALSTARS |
| Submission done | Larimar rolling BLA complete, Arrowhead sNDA submitted, Kyverna BLA complete, AEON IND submitted, Immunome EU MAA validated |
| Presentation given | Nkarta at ACR |

The company's own later release, usually already stored, says so. The cause is ADR 0080's: the extractor reads forward-looking statements only, and `window_matches_words` rightly fails a window that ended before its own release, so a "reported topline data" release never makes a claim that updates the entry. ADR 0080 fixed this for mergers only. Loosening either check would weaken a verification check, which AGENTS.md forbids. These statements also use fixed phrasings ("announced positive topline results", "completed enrollment", "submitted", "validated", "were presented at"), so plain code can read them.

## Decision

1. **Who resolves.** The writer (`publish_claims`), inside its lock and transaction, right after ADR 0080's `close_deals`: `catalyst.publish.happened.resolve_happened`. Plain code, no model calls, no new spending.
2. **What it looks at.** Every open (upcoming or slipped) entry the gate wrote of type `topline_readout` (interim data included, counted apart as `interim_data`), `enrollment_completion`, `regulatory_submission`, `regulatory_acceptance` or `conference_presentation`, whose creating claim names a drug. An entry without a drug is never resolved. A submission entry whose own title or quote is about starting one ("initiate the rolling BLA") is left alone: a completion sentence is not its event. For each, the stored 8-K Exhibit 99 releases linked to **the same company**, published **after** the source behind the entry's current window, whose copy is still kept.
3. **What counts as "it happened".** One visible sentence (as `strict_text.visible_text` reads the page, so hidden text never counts), before the first "About ..." or forward-looking-statements heading and not itself opening "About ...", cut as ADR 0080 cuts sentences, that states in the past or perfect tense an event of the entry's type:
   - readout: "announced / reported / released / shared / disclosed ... data / results / readout / findings", "results ... were reported", "met its primary endpoint"; not when the words between say other data ("new", "additional", "updated", "long-term", "follow-up", "preclinical", "financial", "presentation", "design" ...);
   - enrollment: "completed (patient) enrollment / randomization", "enrollment ... is / was complete(d)", "fully enrolled", "the last patient was enrolled", "announced the completion of enrollment";
   - submission: "submitted / filed ... NDA / BLA / MAA / IND / sNDA / sBLA / CTA / application", "completed the (rolling) submission", "the BLA was submitted", "announced the submission of"; never a module, portion or part, a start, a patent or abstract, a response or comments, or a designation request (orphan drug, breakthrough therapy, fast track, rare pediatric, RMAT); "rolling" counts only with "completed" or "completion". A validation or acceptance also shows the submission happened;
   - acceptance: "accepted / validated (for filing / review) the ...", "the MAA has been validated", "announced the acceptance of", always with an application word in the sentence and never about a designation;
   - presentation: "presented ... at", "was / were presented", "delivered a presentation"; never a trial-in-progress poster or one on a study's design or rationale.
   No future or conditional word may stand anywhere in the sentence ("expects", "anticipates", "will", "would", "may", "plans", "on track", "to be", "if", "once", "until", "pending", "subject to", "scheduled", "accepted for presentation", "to present / report / submit" ...). No denial or history word may stand before the statement or inside it ("not", "no", "yet", "previously", "earlier", "already", "following", "after", "before", "since", "when"). Present-tense headlines ("Announces Topline Results") do not count.
4. **It must be this entry's event,** read with ADR 0082's strictness:
   - **the same drug,** by ADR 0062's name rule (`drug_names_agree`, with the reference tables of the company as ADR 0082 uses them): "NAME (OTHER)" is one drug. For an entry that names its drug alone, a joining word anywhere in the sentence ("and", "in combination with", "combined with", "plus", "+", or "with" before a drug-like name: a code, a capitalised name or a drug-name ending such as "-mab") may make it another programme, so nothing happens; "patients with TED" and "with placebo" are not joining words. An entry that is itself a combination is matched by its whole name;
   - **the same indication,** as ADR 0082 compares both: as the entry's creating claim states it and as its indication record is named. A disease the sentence names after "in", "for (the treatment of)" or "patients with" (a phrase holding a disease word, or a short form in capitals, with a short form in brackets after it read too), or any stored indication name standing in the sentence, must be the entry's (one holding the other, word for word). An entry that states none, or a sentence that names none, agrees: one side none;
   - **the same study,** when the entry has one (its linked trials' study names, and code words after "Phase N" or before "trial / study" in its own title and quote): the sentence must name it and no other study. An entry with none is resolved only by a sentence that names none;
   - **the same phase, stage (interim, final, topline), part, cohort, time point, part of the study and application** (NDA, BLA, MAA, IND, sNDA, sBLA, CTA, in short or long form): both sides state the same, or neither does. A time point is a week or month count ("12-week", "Week 24", "Month 12"); a part of the study is "initial", "preliminary", "the first cohort" or "the first N patients", "dose-escalation", "dose-expansion", "extension" (or OLE), "sub-study", "arm" or "portion". Part A is not Part B, 12-week data are not 52-week data, an IND is not an NDA, and a mark named on one side only is unsure;
   - **the same regulator or region,** where the entry states one ("EMA" or "MAA" is `eu`; "FDA", "BLA" or "NDA" is `us`). An entry that states none does not care: "submitted an IND to the FDA" resolves "submit an IND";
   - **for a presentation, the same meeting:** the entry names exactly one meeting after "at" or "during" (years, ordinals, "the", "annual" left out; "at Week 24" is no meeting) and the sentence names that one, and only it;
   - **no earlier date:** a date in the sentence (a day, month, quarter, half or year) that ends before the entry's own source was published makes it another, earlier event ("In June 2026, Disc announced topline results ..." against an October source).
   A sentence that fits two open entries of one type (one drug under two records, two indications) resolves neither. When unsure, nothing happens.
5. **What it writes.** For a match, in one transaction:
   - a claim of its own: agent `event_resolver`, prompt id `happened_events`, version `1.0.0`, provider and model `plain code`; the sentence as its **verbatim quote**, placed by `find_quote` in the stored copy's text (`text_version` recorded); its field is `happened:<catalyst id>`; its value names the status, the kind, the type, the drug, and the marks, studies and meetings of the event (decision 7);
   - a `status` change from the open status to `resolved`, citing that claim, later than the entry's last change;
   - the entry's status set to `resolved`. **No migration.**
   The read layer shows the release and its quote as the source of the status, and the resolution in the entry's history.
6. **It only resolves.** It never creates or moves an entry and never publishes anything new: the writer places only extractor claims, so an `event_resolver` claim is never a candidate, and no check, decision, second reading or review row is made for it. A resolved entry is in no section of the weekly issue and in no calendar read (tested).
7. **The event does not come back,** with ADR 0080's safety fixes. The writer's index keeps these entries aside (`LiveIndex.happened`), as it keeps closed deals. A claim about the same company, type, drugs and trials from a document published **no later than the release that resolved the entry** (the cutoff is that release's publication, not the run's time) is held as "the event already happened; an older release cannot reopen it" **by default**. It goes through only when it names something outside the event: another value of a mark the event states (a Phase 3 claim beside a resolved Phase 1 readout, interim beside topline), another study where the event names one, or another meeting where it names one. A claim that names nothing the event does not, or names a mark the event never stated, is held. A merged entry (ADR 0082) whose kept entry is resolved this way is set aside with it, with its cutoff and facts.
8. **Safe to re-run.** A resolved entry is open no more, so a re-run reads nothing for it and writes nothing; the claim insert also ignores a duplicate.
9. **A dry run first.** `catalyst sweep-happened --dry-run` runs the same finding code (`find_happened`) in a read-only transaction and writes nothing. It prints counts by kind (no names or quotes). With `--seal-to <public line from seal-keygen>`, it also prints a sample of up to 40 entries it would resolve (taken in turn from each kind: company, title, window, quote, release link and dates) sealed with the export's seal (ADR 0034), so the owner and master control can check it before the nightly writer resolves live entries. Without `--dry-run` it refuses, since the live sweep runs in `publish-claims`.

The Opus review of PR #200 at b9df5f2 added the indication test, the joining word anywhere in the sentence, the time points and parts of a study, and the designation and trial-in-progress exclusions; each case it named is a test.

## Alternatives

- **Teach the extractor past events.** A prompt change needs new gold-set entries and a new score (AGENTS.md) and spends model money nightly; the phrasing is fixed enough for plain code.
- **Loosen `window_matches_words` so a passed window can publish.** Weakens a verification check; forbidden.
- **Resolve when the window has passed.** The outcome agent's work, and wrong for a slip: a passed window says nothing about whether the event happened.
- **An `outcome` row.** Recording a result (met, missed) is the outcome agent's work, with its own categories; the status change already carries the source and quote that the event happened.
- **Match on drug and type alone.** A drug often has several trials, parts and submissions; resolving the wrong one would hide a live entry. Rejected for "when unsure, do nothing".
- **Keep withdrawing by hand (ADR 0070).** Each needs a person and a pull request, and resolving is the true status, not a withdrawal.

## Consequences

- The shapes of all twelve listed cases resolve in tests. On live data a case resolves only if the company's release is stored for the same company, its copy is kept, and its sentence passes every test above; a release worded otherwise ("data ... will be featured", a present-tense headline only) leaves the entry open until its window ends: a missed resolution, never a wrong one. The dry run shows the live count by kind before the first nightly run that resolves.
- A resolving claim keeps its release's copy, since the copy now backs a claim (ADR 0066 decision 10).
- The writer reads the copies of a company's releases published after an open entry's source on each run until the entry is resolved or its window ends. These are plain-code reads of stored copies, a few hundred a night at most.
