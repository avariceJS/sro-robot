# From a docket to a prepared appointment

The staff member enters a case number, checks evidence where necessary,
supplies office decisions and proceeds to the next case. Measure elapsed
time and manual edits. A completed local draft, an open external form and a
verified registry entry are distinct outcomes.

## Current iteration

Delivered locally on develop: the search workspace normalizes pasted dockets,
looks up shared KAD work, distinguishes earlier reviewed work after a rerun
and keeps acts separate. The worklist emphasizes the docket, act date and
review action. Coverage includes two staff, repeated recognition and rejection
in `test_office_docket_lookup_shows_each_act_without_merging_or_changing_receipts`.

Helper 0.3.5 can inspect one visible PDF without an employee click on an
undated ordinary search. The application checks the printed caption and
debtor evidence before staging a reviewable person and appointment. A changed
PDF requires manual selection. Multiple visible acts remain explicit choices,
with title ordering and a local filter. The extension and KAD protocol were
exercised with synthetic pages, not a live KAD case or browser-store release.

The responsive review workspace now links omissions and uncertain values
to their fields. Explicit source lookup navigates to the matching mark.
Only the active connector is visible. The latest selection wins even after
a slow page response. Synthetic Chromium checks cover both screen sizes,
address completion and delayed navigation. Keep scanned pages without
geometry available for manual inspection.

Helper 0.3.6 adds checked list search, sequential intake, deferral and
receipt-based recovery in the same profile. See [helper administration](KAD_HELPER_ADMIN.md)
for persistence and recovery limits. Packaged Chromium exercised two
synthetic acts, loss of a successful import response, reload before
acknowledgment, a concurrent tab, pause and reopening a deferred result.
The extension suite tests lost buffers, access challenges, key rotation
and mismatched bytes. PostgreSQL tests cover exact per-employee replay.

The read-only **Статистика КАД** report groups the first receiving task
and subsequent generations of each linked PDF across the office. It counts
the first recorded approval, field differences from today's rendering of
stored OCR, and first versus current readiness for linked assignments.
See [workspace measurements](WORKSPACE_UI.md#kad-office-measurements).
Keep legacy uploads without a source-run link outside the denominator.

Ready appointments now prepare grouped fields from the saved review and
support an explicit read-only search for the docket. The lookup is scoped
to current debtor and assignment revisions. Synthetic Chromium exercises
replacement of WebForms controls and separate zero, one, multiple and
unconfirmed results. The native blank remains unqualified. See
[appointment boundaries](APPOINTMENTS.md#external-sroarbitr-boundary).

Concurrent staff actions across reprocessing runs now share a guard for the
selected KAD occurrence. Two approvals without identifiers cannot create two
source cards. A competing version can lead to the earlier work for comparison.
Only one current, compatible assignment for the exact document and chosen
debtor may be reused. See `tests/test_kad_source_identity.py` for two-session
races, competing edits and rejection recovery.

Next: close the return path to KAD search after an appointment. Keep competing
acts explicit and distinguish general orders from specific appointment grounds.

## Acceptance checklist

- [ ] Docket only. Normalize pasted numbers. Select automatically only on
  evidence from the source act, including the docket, act type and debtor
  role. Keep the candidate inventory, selection reason and exact PDF identity.
  Explain competing options. A partial chronology or the newest title alone
  cannot establish the intended act.
- [x] Review. Legible responsive navigation, search and worklist. Show
  uncertain or conflicting values first with source highlights and corrections
  in context. Keep all other values and the original available for inspection.
- [ ] One journey. Review the debtor once, reuse a confirmed match and
  carry the verified act into the appointment. Preserve separate refusal and
  standard paths, employee choices, save-and-exit and next-case navigation.
- [x] SROArbitr. Prepare the appointment from the reviewed local draft.
  Verify field ownership and WebForms postbacks on isolated fixtures.
  Keep ambiguous outcomes separate from success. No external Save, Send,
  assignment Add, existing-record edit or bypass of write guards.
- [x] Batch. Paste a list, validate it, retain order and durable per-employee
  progress, use bounded ordinary KAD requests, pause on challenges, resume
  after interruption and reconcile unknown receipts before retrying.
- [x] Reuse. Surface existing work across staff for a docket. Prevent duplicate
  debtors and assignments under concurrent requests. Different acts for one
  person remain distinct. A matching docket is navigation only. Fresh person
  blanks on repeated explicit requests remain a temporary local test exception.
- [x] Measurement. Report observed elapsed times, reviewed field corrections,
  unchanged reviews, automatic selections, ready assignments and reasons for
  manual intervention. Specify denominators and missing data. Exclude replay
  double counting and do not infer staff hours saved from elapsed time.

## Verification

Use synthetic acts, disposable PostgreSQL and browser tests with external
writes blocked. Check keyboard navigation, narrow and desktop screens,
two employees, repeated PDF, new act, ambiguous or stale identity, and
interrupted processing. Publish reviewed stages to develop. Record live
external qualification and deployment separately from local verification.
