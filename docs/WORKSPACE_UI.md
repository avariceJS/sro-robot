# Staff workspace

## Main work areas

The authenticated home page opens KAD act search at `/debtors/intake`. Staff
enter a docket and optionally an act date, resolve any competing PDFs, and compare the extracted
fields with the original. **Загрузить PDF с компьютера** opens the upload form
directly below search. Helper setup is available when the helper needs attention.
The workspace links to both debtor registries,
appointments and mixed upload. The header is the single entry point for
general section navigation. On small screens open **Разделы**. Keep
contextual actions on the page when they open an upload control, carry
forward a case or date, or return to a specific batch or OCR attempt.

On desktop, select a name, case or date column in the debtor or assignment
registry to sort the visible page. Select it again to reverse the order and
a third time to restore the server order. Search and state filters apply to
the registry. Pagination continues to use the original server cursor.

In recognition-only batch results, filename and state filters stay active
during refresh. Group totals describe the full batch. The match count shows
the filtered subset. The separate external-action workflow keeps selections
visible. Each flagged document retains a role check beside the filename.

Both debtor registries accept pasted images, dropped files and a file picker
directly above the list. Each selection starts local recognition immediately.
The status row links directly to the document for review. Pasting into search
keeps normal editing behavior. The assignment debtor picker and manual entry
form do not listen for files. The [upload guide](BULK_PROCESSING.md) covers
interrupted selections and recovery.

Person cards and organization/IP cards are separate
internal records. Appointment drafts are separate records: debtor-linked drafts
reference a selected reviewed card, while applicant-role source drafts can await explicit
debtor selection. Creating or editing either internal object does not write to
SROArbitr.

A complete docket triggers a read-only lookup in the shared KAD worklist.
The office shows up to five matches, with current acts first and earlier
reviewed work marked **Ранее**. The links never attach a new act to a debtor
or create an assignment. The search stays available if the lookup fails.
The personal intake history remains scoped to the employee's own receipts.

KAD is the primary intake path. Both registries list pending KAD reviews
above existing cards, using the destination stored during recognition.
People go to **Физические лица** and companies and sole proprietors go to
**Юрлица и ИП**. A **Требует проверки** row opens the source review and
uses the same proposed fields. It is not eligible for appointment selection.
Unclassified acts remain in KAD. Confirmation replaces the pending row with
the internal card. There is no second copy of the pending identity.

Repeated recognition of one selected PDF keeps the latest completed review
in the list. An earlier tentative card that still holds the same INN remains
accessible from that row. Reviewed cards remain independent. A case number
alone never groups different acts.

The debtor registry shows internal confirmation separately from SROArbitr
record links and reconciliation. Manual card entry is
available alongside document intake. A new manual card is an internal draft
until an employee reviews and saves it as reviewed. Review fields, source
document and any OCR suggestions stay available for comparison. An SRO record
link is not shown as verified unless the application has a confirmed saved
record reference.
Debtor cards with a linked PDF use the same paged viewer as document review
and appointment evidence. Pages load when staff scroll to the viewer. The
original remains available for download.
Retry a temporary preview failure in the viewer. The last decoded page of
the same act and unsaved edits remain available during the retry.

Employees correct the fields and explicitly confirm or cancel. Confirmation
may create or update an internal reviewed card under the
normal duplicate and concurrency checks. OCR suggestions do not establish the
debtor identity, authorize external actions, or replace review of the source.
Use **Поиск в КАД** to reach the document list. To stop working
on a particular import, use **Отклонить…** on its row and confirm. The office
returns to the same list. Rejected imports retain the original and audit history.

In a person card, **Сохранить и выйти** saves the edits and returns to the
registry.

## Appointment drafts

In desktop KAD person review, **Сохранить и открыть назначение** confirms
the debtor and opens the assignment for that act, including a staged draft.
Expand **Назначение по этому акту** and check the operative part when the
assignment basis was not recognized. Other reviews offer **Подтвердить и
подготовить назначение** where applicable.
The assignment waits for office data and can be resumed from the assignment
list. On an appointment linked directly to a KAD source run, **Сохранить
и выйти** returns to the focused docket field and shows a one-time saved
indicator. Manual appointments and
legacy sources without a run return to **Назначения**, where **Продолжить
заполнение** reopens the saved record. **Завершить
назначение** validates the required data and leaves the completed form open
for review and court package preparation. See [Internal appointment preparation](APPOINTMENTS.md).

Open **Комплект для суда** on the saved assignment to attach the official
forms, review them as PDFs and download the checked package. Normal
appointments include the selected practitioner's signed consent for the case.

Employees can start a separate internal appointment from a reviewed debtor
card at `/assignments/new`. The page lists reviewed cards for explicit employee
selection; it does not match by name or case automatically. The new appointment
is an internal draft. Only case number and court may be copied from warning-free,
sufficiently confident source values; other fields remain for employee entry.

A separate source path may create an applicant-role appointment draft from
role-bound applicant evidence. That draft can retain its source task and
applicant value while `debtor_card_id` is empty. The UI identifies the debtor
as unselected and requires staff to bind an explicitly chosen reviewed card
before using the draft. It is not treated as a debtor match. Both paths permit
incomplete drafts, record revisions and their authors, and reject stale
concurrent edits. One reviewed card may support multiple distinct appointments.

## SRO preparation and external-save boundary

SRO form preparation is separate from internal card and appointment work. The
code has guarded person-card and legal-entity/IP adapters with scoped fields
and preview/save checks. Their presence does not authorize their use or qualify
every external action. Assignment form preparation, assignment selectors, and
a safe external assignment Add path are not qualified. An internal card or
appointment must never be described as an external SRO record.

Where the current guarded path presents a save decision, the authenticated
employee reviews the current preview and explicitly chooses Save or Close
without saving. The initiating employee, current preview token and existing
API/worker/client guards constrain that action. Save is not implied by OCR
confirmation, internal card approval, appointment creation, preview
completion, timeout, or a worker request. Do not broaden selectors or bypass
guards. The server person preview shows a cropped general form first and, if an
address is present, a second image in the same album. Use the arrows to switch.
The address image is an offline copy of the vendor panel filled with the
values prepared for the subsequent Save.

In the local desktop office, Chrome's KAD helper opens one tab for the
person preview in the employee's current window. The confirmed official form
loads in the background. After the origin and fields are checked, the helper
shows the filled form with submission disabled. Click a main section or use
the left and right arrow keys to switch panels locally. Nested editors stay
closed. The Chrome profile must have its own SROArbitr sign-in. The helper
does not import server session state.

On a local person review, **Сохранить на нашем сайте** returns to the
empty KAD search with the case number field focused. If a duplicate is
found, the corrections stay with the reviewed task and the original card
is unchanged. A conflict requiring correction keeps the review open.

**Открыть бланк СРОАрбитра** sits next to
the editable fields and commits them first. Only the handoff or a read-only
view uses the header control. Another employee can still inspect an existing
record without submitting the editing form. During local testing only, each
separate creation request opens a fresh blank from that act, including when
a duplicate exists or a prior blank failed. For normal operation, check for
an existing debtor before Add, reuse a confirmed match for the assignment
and stop for staff review if the match is ambiguous.
An Add may leave an empty vendor row even if Save is never clicked. The
request does not reuse an old form or update an existing vendor record.
Concurrent clicks during preparation share the active request. Helper 0.3.4
binds polling to that request. Queue redelivery cannot authorize a second
Add. On a blank, Contacts shows the reviewed address in one line in the
detached Street input. The nested editor stays closed, the website publication
field stays untouched. SNILS is excluded from staff forms, new debtor cards
and the SROArbitr handoff. This preview does not exercise
vendor address parsing or persistence. Use synthetic registries for tests.

The debtor and assignment preview buttons retain their existing lookup and
reuse rules. The automatic request comes from the explicit review action, while an
ordinary task link can only resume polling for work already started.

If an external result is unknown, keep it in reconciliation-required state.
Use read-only evidence to reconcile the outcome before any retry; do not turn an
unknown result into success or retryable failure. Never edit an existing SRO
record, use Save/Send during testing, or treat a preview as persisted data.

## Runtime flags

`SRO_RECOGNITION_ONLY` restricts SRO actions. The separate
`SRO_MANUAL_PREVIEW_ENABLED` can admit the narrow manual person-card preview
path while recognition-only mode is active; that path is restricted to review
and close without saving. `SRO_EXISTING_CARD_TEST_MODE` disables duplicate
lookup and blocks Save for the existing-card test path. These flags default off
in application settings. `SRO_LOCAL_PERSON_WINDOW` defaults on for the macOS debug office. It enables the Chrome helper handoff and is disabled in production settings.
Web and worker configuration must agree. Change flags only when work is idle. A flag does not grant authority to save a
real record or qualify an unverified flow.

## Maintainer guidance

- Keep internal card, appointment, source task, and external SRO receipt states
  distinct in labels and actions.
- `app/web/styles/foundation.css` defines tokens, typography, shell, forms and
  feedback. `worklists.css` owns tables, search and intake. `app.css` combines
  these with evidence controls and workflow-specific styles. Use the shared
  Jinja shell and native controls. Do not mount a second component runtime.
- Run `npm ci` and `npm run build:css` after dependency changes. Rebuild after
  template or style edits. Commit generated CSS, local icons, Inter Latin and
  Cyrillic subsets and the OFL notice. The build uses Tailwind 4.3.0, Flowbite
  4.0.2 and Fontsource Inter 5.3.2. The browser requests local assets only.
- HTMX replaces the task list. Keep the document scroll position on the page
  and feedback outside the replaced fragment. Check polling failures, restored
  connectivity, keyboard sorting, mobile rows and preserved form edits.
- Keep destructive or external decisions explicit and attributable to the
  initiating employee. Preserve unsaved edits and stale-write conflicts.
- Keep unknown external outcomes on hold for read-only reconciliation.
- Route manual debtor-linked appointment creation through `/assignments/new`
  and reviewed-card selection. Preserve applicant-source drafts awaiting an
  explicit debtor link; do not add automatic matching.
- Treat screenshots, OCR values, static help text, and internal drafts as
  evidence with limits, not as external SRO qualification.

Relevant implementation: `app/api/routes_assignments.py`,
`app/api/routes_tasks.py`, `app/services/assignments.py`,
`app/web/templates/review.html`, and `app/settings.py`.

## KAD office measurements

The authenticated **Статистика КАД** link opens an aggregate, read-only
office report. The window is a rolling 24 hours, 7, 30 or 90 days from
the first task's database creation time. One source means one selected
PDF occurrence within a KAD card, including all of its generations. Receipt
replay, employee count, and repeat approval do not increase that denominator.
Older uploads without a source-run link are outside the cohort. Linking
such an upload later can change its original period's report.

- Count the first intake selection mode, including unknown historical
  modes. Automatic inspection indicates how a PDF entered the system.
  Only staff review can confirm the information.
- Measure elapsed time from intake to the first recorded recognition,
  employee approval event, and assignment revision ready for review.
  Exclude missing and negative intervals separately for each median.
  This includes queue time and staff breaks. It excludes pre-import
  browsing. There is no baseline for inferring labor savings.
- Compare submitted fields only if they still match the first approval
  digest. Reconstruct the unedited form using the current field projection
  on stored recognition, including candidate prefill. This counts changed
  fields, not keystrokes or later corrections in a debtor editor. A missing
  snapshot or incompatible form is unmeasured. Changes in prefill logic can
  change this comparison. The first approval remains a historical milestone
  after a later edit or rejection.
- For sources without an approval, show one reason from the newest run.
  Current readiness counts acts with at least one linked ready assignment,
  including applicant drafts. Earlier readiness survives a return to draft in
  the time measurement. Local status never establishes SROArbitr persistence.

No OCR values or case identifiers are returned by the report. Coverage is in
`tests/test_kad_metrics.py` and the disposable PostgreSQL test
`test_metrics_use_first_act_receipt_and_distinct_review_deltas`.
