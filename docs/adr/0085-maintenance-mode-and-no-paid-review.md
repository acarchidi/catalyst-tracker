# 0085 — Maintenance mode: no new features, no paid review or overseer

- **Status:** accepted
- **Date:** 2026-12-09
- **Roadmap item:** none; a change to how work proceeds and what it costs (owner decision, 2026-12-09)
- **Supersedes:** ADR 0006 (the paid automatic review as a required check), ADR 0019 Part B (the build overseer), ADR 0045 (the outage workaround, which is moot); ADR 0055 part G (the full issue reviewer)
- **Amends:** ADR 0007 (the robot waits for CI only) and ADR 0036 (the reviewer's model, and no overseer or `overseer-hold` condition)
- **Owner's written OK (2026-12-09):** asked "Cost plan: stop new features, remove the paid automatic code reviewer and build overseer (keep the free tests and scans), cap model spend at about $1.50 a day so the $50 limit is never hit, use one prepaid key, and stop sending held claims to you. Do you give your written OK?", the owner answered "Yes, do all of it". For the newsletter they chose "Weekly, one paste". Their reason: "make this entire process 10X cheaper and for me to need to intervene in it 5X less... every piece of friction on my end is killing this entire project". This is the written OK that AGENTS.md requires before a required check is removed. It covers removing the "Claude review" required check and nothing else; spending caps and the nightly job change in their own pull requests.

## Context

The "Claude review" and "Overseer" jobs have failed since late November in about 0.4 seconds with `is_error: true` and zero cost, most likely a billing block on `CATALYST_REVIEW_API_KEY`. ADR 0045 let the agent merge around the outage, and its own end condition (a review returning a verdict) never came. Even when they worked, the review and overseer cost money on every push to a ready pull request, and the owner was pulled in by held claims and setup steps. The owner wants the project about ten times cheaper and about five times less work for them.

## Decision

1. **Maintenance mode.** No new roadmap features. Agents only (a) run the nightly job and the weekly issue, (b) fix breakages, and (c) cut costs. A new feature starts only at the owner's explicit request. Unticked roadmap items stay as a record of what was planned; "start" or "continue" means maintenance work.
2. **Remove the paid review and overseer.** Delete the workflows `claude-review.yml`, `overseer.yml`, and `review-key-check.yml`, with `scripts/review_verdict.py`, `scripts/overseer_verdict.py`, `config/overseer.toml`, and their tests. "Claude review" stops being a required check in `scripts/merge_gate.py` and in `.github/rulesets/main.json`. The free checks stay required: "Lint, types, tests, migrations", "Dependency audit", and "Secret scan". `CATALYST_REVIEW_API_KEY` is no longer used and can be deleted from the repository secrets.
3. **Merging.**
   - The merge robot merges a ready `claude/` pull request once the three free checks pass on its latest commit. It starts from the CI workflow only.
   - Owner-path pull requests (the list in `scripts/merge_gate.py`, unchanged) are left by the robot. The coding agent (master control) merges them after the three checks pass and one separate reviewer subagent says OK with no open blocking finding. The reviewer runs on the Sonnet model, or on Opus only when the change touches the publish gate, verification, the merge rules (the merge robot, `scripts/merge_gate.py`, any workflow, `.claude/`, AGENTS.md or CLAUDE.md), or a spending cap. It reads the rules from main and reviews the same head commit that passed CI.
   - These "never" rules stay: never raise a spending cap, lower a score floor, weaken a required check, or add a permission to `.claude/settings.json` without the owner's written OK in the conversation; never push to main; never approve a pull request; never remove a `hold` label. (This decision's own OK is recorded above.)
4. **Owner touches.** One weekly paste of the newsletter, and a top-up of the prepaid credit about once a quarter. Held claims are never routed to the owner; they stay unpublished. Agents ask the owner only for what only the owner can give, batched into one request.
5. **The cheap weekly issue** (changes `docs/weekly-issue.md` and `docs/issue-review.md`; replaces ADR 0055's full reviewer). One private export. The free and paid issues are built with plain code, applying the editorial filters. `catalyst review-issue` runs. A plain-code check flags suspect entries: the window ended; the only source is older than 90 days; a stale company name; a deal date that has passed; a duplicate. Only the flagged entries are checked on the web. No Opus reviewer runs unless something looks wrong; this replaces part G's full reviewer and the news check of every Due entry. The timeline image (step 6) is dropped. Delivery: the newsletter session sends the built issue to master control, which sends the owner one push with the private page link; the page has copy buttons for the free post, the paid post, and the note. The paid post never goes into a message.

## Alternatives

- **Fix the review key and keep the review.** Keeps the second opinion but keeps its cost and its failure mode.
- **Keep the review but run it only on owner-path pull requests.** Cheaper, but still a paid key that can fail, which is what stopped work.
- **A cheaper model for the review.** Still a key, still a bill, still a way to block merges.

## Consequences

- Ordinary pull requests are checked by tests and scans only; nobody reads them before merge. This is accepted for maintenance work, which changes little. Every merge stays revertible.
- Owner-path changes keep one independent reviewer, run by the agent at no separate key cost.
- Held claims wait unpublished until the pipeline's own checks release them. The review-queue screen (ADR 0042, part 2) is no longer planned.
- Historical ADRs that mention the review or overseer stay as written; this ADR is the current rule.
- The flag check is described here and in the two docs; it runs as plain code in the session until it is added to `catalyst review-issue` in a later pull request.
- A role reaching its daily cap is the normal end of a run and raises no issue; only spending past a cap does.
- Follow-up pull requests (not this one): the model spending caps, one prepaid key, and the nightly job.
