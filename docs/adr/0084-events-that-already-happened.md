# 0084 — A candidate report of events that already happened, for reviewed withdrawals

- **Status:** accepted
- **Date:** 2026-12-07
- **Roadmap item:** none; a root-cause aid after the pre-publication reviews of the 30 November issue
- **Amends:** nothing in the writer. It feeds ADR 0070's reviewed withdrawal list; the extract workflow gains a read-only mode

## Context

The pre-publication reviews of the 30 November issue found about 25 published catalysts whose event had already happened, all still listed as upcoming. Many rest on May to August filings with half-year windows ("topline data in 2H 2026"). Typical cases:

| Kind | Cases |
| --- | --- |
| Topline or interim data already reported | Viridian VRDN-008, Disc APOLLO, Monte Rosa GFORCE-1, Janux JANX011, Acumen ALTITUDE-AD |
| Enrollment completed | Coya ALSTARS |
| Submission done | Larimar rolling BLA complete, Arrowhead sNDA submitted, Kyverna BLA complete, AEON IND submitted, Immunome EU MAA validated |
| Presentation given | Nkarta at ACR |

The company's own later release, usually already stored, says so. The cause is ADR 0080's: the extractor reads forward-looking statements only, and `window_matches_words` rightly fails a window that ended before its own release, so a "reported topline data" release never updates the entry. ADR 0080 closes mergers automatically, because a completed deal is stated in a few fixed phrasings.

The first version of this ADR did the same for these six kinds of event: plain-code word rules in the nightly writer resolved an entry and held older claims about it. Two Opus reviews of PR #200 (at b9df5f2 and d746c05) each found that the rules still let in another event of the same drug. The first review found another disease, a combination joined far from the drug's name, and part of a study or another time point ("12-week" for a "52-week" entry, "the first 20 patients", "the open-label extension"). After those fixes, the second found "ZX-101 with chemotherapy", "added to standard of care", "on top of background therapy", a UC entry closed by "in Crohn's" or "in GvHD", and "at the 300 mg dose" or "the Japanese cohort". It also found safe misses on real wording ("EPP and XLP", "patients with TED" against "thyroid eye disease"). Clinical results are worded too freely for word rules to tell, unattended, which event a sentence reports. AGENTS.md says to stop after an approach fails twice, so automatic resolving is dropped.

## Decision

1. **A report, not a writer step.** `catalyst.publish.happened` only finds candidates. The writer does not run it, and it never writes: nothing is resolved, held or published because of it. The writer, the closed-deals rule (ADR 0080), duplicate merging (ADR 0082) and the live index behave as before.
2. **What it lists.** For every open (upcoming or slipped) entry the gate wrote, of type `topline_readout` (interim data counted apart as `interim_data`), `enrollment_completion`, `regulatory_submission`, `regulatory_acceptance` or `conference_presentation`, whose creating claim names a drug: each visible sentence (as `strict_text.visible_text` reads it, before the first "About ..." or forward-looking-statements heading) in a stored 8-K Exhibit 99 release of **the same company**, published **after** the source of the entry's current window, that:
   - says in the past or perfect tense that an event of the entry's type happened ("announced topline results", "completed enrollment", "submitted an sNDA", "completed the rolling submission", "has validated its MAA", "were presented at"), with no future or conditional word anywhere ("expects", "plans", "will", "on track", "if", "to be"), no denial or history word before it ("not", "previously", "following"), and not a module of a rolling submission, a designation request or a trial-in-progress poster;
   - names the entry's drug by ADR 0062's name rule;
   - does not plainly contradict the entry. A contradiction is another study when both name one, or another value of a mark both state. The marks are phase, stage (interim, final, topline), part, cohort, time point ("12-week", "Week 24"), part of the study (initial, first cohort, first N patients, dose-escalation, dose-expansion, extension, sub-study, arm, portion, a dose such as "300 mg", a group such as "the Japanese cohort") and application. Another region the entry states, another meeting both name, or a date before the entry's source also contradicts.
   Up to three sentences per entry are listed.
3. **Flags, not refusals.** Anything less sure is still listed, with flags for the reader: wording that may give the drug with another treatment ("and", "with" before a drug-like name, "in combination with", "plus", "chemotherapy", "inhibitor", "added to", "on top of", "background therapy", "standard of care"); a disease the release names that may not be the entry's, as written or as matched (one holding the other, or one the other's short form: "TED" is "thyroid eye disease"); a study, mark or meeting named on one side only. False positives are acceptable because a person reads every candidate.
4. **Each candidate row** gives the entry's id, kind, company, title, window and window source date, **every extractor claim ID its history cites**, the release sentence **verbatim** (placed by `find_quote` in the stored copy), the release's link and date, and the flags.
5. **How it is run.** `catalyst sweep-happened` reads in a read-only transaction. It prints counts only (entries by kind, entries with an unflagged sentence, flag counts; no names or quotes). With `--seal-to <public line>` it also prints every candidate sealed as the export is (ADR 0034). With `--out <file>` it writes them to a private file. The extract workflow's new `sweep-happened` mode copies the estimates-sample pattern: it needs `public_key` first, puts the counts in the job summary, and prints the candidates only sealed.
6. **What a person does with it.** The owner, master control or a reviewer opens the sealed file and checks each candidate against its release. A confirmed one goes on `config/claim_withdrawals.toml` by its claim IDs, with the release as evidence. ADR 0070's reviewed path then unpublishes it and holds older claims about it.

## Alternatives

- **Resolve automatically by word rules (the first version).** Rejected after two Opus review rounds, each finding wrong resolutions that word rules let through (decision context).
- **A model-based outcome reader.** It could read each later release and say which entry, if any, it settles, with its own gold set, score and spending cap (spec: Outcome agent). It may come later; until then, this report narrows a person's reading to a short list.
- **Loosen `window_matches_words`.** Weakens a verification check; forbidden.
- **Keep finding these by hand.** The report does the search, and the person only confirms.

## Consequences

- No live data changes from this ADR. Stale entries leave the issue only through reviewed withdrawals, as today.
- All twelve listed cases appear as unflagged candidates in tests. On live data a case appears only if its release is stored for the same company with its copy kept.
- The workflow mode costs nothing (no model call) and writes nothing. It needs a one-off key from `catalyst seal-keygen`, as the export does.
