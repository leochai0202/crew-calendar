# Roster task classification and people integrity implementation plan

> **For agentic workers:** Use superpowers:executing-plans for this focused repair and a final independent review. Do not restore flight preparation.

**Goal:** Classify tasks from their original task type and preserve all sourced people text without cross-task borrowing.

**Architecture:** Read the existing mission page's structured task records and independent person DOM nodes. Bind to exactly one date/flight/time task, then reuse the existing parsers and calendar writers. Preserve unrecognized people spans in secondary cleaning instead of deleting them.

**Tech Stack:** Python, existing Playwright page, pytest, existing GitHub Actions.

**Spec:** User-approved concentrated task classification / people completeness request, 2026-12-03; current Google Drive 00 crew-calendar rules.

## Global constraints

- No flight-number suffix classification, OTP/login changes, schedule changes, Flighty changes, or flight-prep reactivation.
- Preserve UID, times, timezone, alarms, source order, historical events and last-good.
- Real records and complete people evidence stay local; public tests use synthetic people and task IDs.
- Missing source evidence is reported, never filled using other tasks or invented names.

## Review focus

- Similar or identical time ranges must not bind a summary to unrelated tasks.
- Partial, long and mixed-language people spans must survive both extraction and secondary cleaning.
- Missing segment people must not inherit the first segment's roster.
- Typed positioning tasks must not become flights in the multi-segment path.
- Historical correction must modify only uniquely matched events and retain all other bytes/UIDs.

### Task 1: Source binding and classification

**Files:** `crew_calendar_main.py`, `tests/test_roster_source_integrity.py`.

- [x] Add synthetic regressions for structured records, DOM names, ambiguous matches, X/Y independence, mixed-day tasks and multi-segment positioning; verify RED.
- [x] Capture original task metadata and person nodes; match a unique same-day task by flight/time. Use explicit source type before same-task summary/DOM labels. Never treat flight-like structure alone as proof of flight duty.
- [x] Apply the same classification to multi-segment items and remove whole-day people fallback / ordinal task borrowing. Verify GREEN with existing calendar tests.

### Task 2: Lossless people fallback

**Files:** `crew_calendar_main.py`, `clean_ics_people.py`, `tests/test_roster_source_integrity.py`.

- [x] Add RED regressions for long Chinese and mixed names, tagged names, partial splits, training people and secondary cleaner order/completeness.
- [x] Prefer structured people and independent same-task DOM nodes. For text fallback retain unmatched spans; remove only demonstrable non-people fields.
- [x] Verify end-to-end description cleaning and original-marker / ordering preservation.

### Task 3: Historical and deployment acceptance

**Files:** necessary source/tests only; private acceptance material outside Git.

- [x] Reparse the three authorized real historical sources in isolation and compare classification, complete source text, UID/time/alarm, and other-day history.
- [x] Prepare exact-event historical corrections only when unique source identity is verified. Do not publish raw source or new private rosters to the public repository without an authorized delivery boundary.
- [ ] Run targeted tests, UTF-8 full pytest, diff check, independent review, branch and PR CI.
- [ ] Deploy only after admission tests and privacy checks; verify existing production run without triggering OTP. Keep rollback commit and report any evidence or permission blocker.

## Evidence / rulings

- Baseline: `f8a0191a481a06a495704dda5059f711155befcb`; flight-prep disabled manually and in job configuration.
- Authorized private source reads verified explicit task types and separate source people records for all three cases. No names are included in this plan or public fixtures.
- Ruling: run Windows full tests with `PYTHONUTF8=1`; the prior baseline has one locale-dependent test read failure, not a business-code regression. Do not modify unrelated flight-prep tests.
- Baseline main CI `46891498202` completed successfully.
- User explicitly confirmed authority and permission for complete sourced rosters in the existing public ICS outputs. Original records, private diagnostics and real-name fixtures remain excluded from Git.
- Independent review identified summary/detail ambiguity, partial-array truncation, unmarked multi-segment fallback, unfamiliar names, UID reclassification, and cross-date DOM ownership. These received synthetic RED-to-GREEN tests and private offline DOM replay. Removing the user's own radio tag remains permitted by the specification; no separate change was made for it.
- Private historical candidate verifies exact event matches, unchanged UID/time/location/alarm, no duplicate buckets, and byte-identical unrelated event blocks. No production data has been changed at this point.
