# Staff workspace

## TEST workspace

Production is opt-in for one Office account. Web and OCR use the same
`SRO_TRAINING_EMPLOYEE_ID` and `SRO_TRAINING_PASSWORD_FILE` from private
systemd drop-ins. The signed Office login, current active employee and
session-bound selector must agree. Display names grant no access.
Login and logout clear the selector. Keep debug disabled.

Provision a fresh loopback database under the name derived by
`app.training.database_url()` from the Office database and employee ID.
Run Office migrations there with a separate owner, then call
`scripts.dev.setup_training.initialize_records` on that database only.
The dedicated `sro_practice` login must have no Office database access or
DDL privileges. Grant runtime DML, read-only schema revision access,
sequence usage and select, and only select/insert on practice receipts.
Keep the password service-owned and private. Use a private sibling
directory (0700), writable for web and OCR, with the binary
`.enabled` marker from `database_key()`. Check both service configurations
and the schema before enabling access. Reconcile all practice OCR jobs
before switching targets or upgrading the practice schema. Production
backups and migrations do not cover the separate practice database.

### Development setup

On the development Mac, run `SRO_ROBOT_ENV_FILE="$PWD/.local-run/local.env" .venv/bin/python scripts/dev/setup_training.py`
with the local stack running. Repeat after schema changes. The command provisions
a new loopback PostgreSQL database with Office migrations, independent data and a
practice receipt table. It reserves IDs above one billion for practice employees,
tasks, cards, operations and assignments. The local Office database must use
the lower range. This setup command is restricted to debug instances.

The **TEST** switch changes workspaces across tabs for the same browser origin.
Wait for active acquisition to stop before switching. Office sign-in still checks
the active employee session. KAD acquisition and configured cloud recognition
are real and can incur charges. The separate OCR job stays in its workspace even
if the user switches back. TEST stores no SRO login session and never dispatches
vendor jobs. Existing Office and vendor records do not populate this workspace.

Use the normal review buttons. Saving to SRO writes an immutable local snapshot
and returns a link under **Тестовый СРОАрбитр**. Finish an assignment before
saving its practice snapshot. Opening the same version twice reuses its receipt.
Switching off restores Office. Practice files, drafts and receipts persist for
the next training session. They are never promoted to Office. Previously
authorized Office jobs are unaffected by the switch.

## Main work areas

At `/debtors/intake`, helper 0.3.11 and the corresponding desktop client
run up to three background searches for the same Office list. Older clients
retain sequential acquisition. Pasting several lines into the single docket
field switches to list entry without submitting. Enter inserts a line.
**Найти дела** or Ctrl/Cmd+Enter starts a search for up to 50 dockets.
Keep that tab open during acquisition. New entries can join the active list
while it fits the 50-row limit. Overflow waits in a separate encrypted list.
Choose by title and date above the progress list. The next available case
appears immediately while the previous PDF is in transit. **Отложить это дело**
releases an unselected case. **Приостановить поиск** stops new admissions,
leaving receipt reconciliation in place for current transfers.
A paused list shows progress and unresolved transfers. Resume explicitly or
remove the list after confirmation. Accepted PDFs stay available in **Сверка**.
The helper still needs its receipt links to reconcile each transfer. Only
unresolved items and recovery actions appear under the search. Completion
offers the queue and a list export. A new search can replace a completed list.

**Одно дело** takes a docket and an optional act date. **Несколько дел или
Excel** opens list entry. Helper connection updates availability without
switching tabs or moving focus. The normal search has no file picker,
manual-mode switch or forced recognition option. The helper still asks for
an explicit act choice when the evidence requires one.

**Шаблон Excel** downloads a two-column workbook. **Загрузить Excel** reads
the first sheet of an XLSX up to 1 MiB. Supply one docket per row under
**Номер дела** and an optional **Дата акта** (Excel date or DD.MM.YYYY).
Use literal values. Check the text before starting. The list export keeps
the current list order and identifies unconfirmed imports. A separate export
covers the current review page, up to 50 acts. Only verified SRO destinations
become links. Download the list before replacing it with another one.

**Сверка** opens the employee's personal KAD queue in the current tab.
**Все** lists the newest receipts first. **К сверке** and **Сверить по
порядку** start with the oldest pending receipt. **Сохранено у нас** shows
approved tasks with a reviewed local card. **Сохранено в СРО** requires a
confirmed, non-simulated record at the trusted origin for the matching
person or firm. TEST uses its isolated registry and a distinct label.
Existing matches, uncertain outcomes and ongoing operations stay separate.
All four primary filters remain available at zero. Counts belong to the
employee and cover the entire stage. Search matches the displayed docket
or participant, including corrected names. Single-page lists with eight or
more rows filter immediately in the browser. In a larger queue, **Найти**
searches the selected stage before pagination. Send the query in the POST
body to keep names out of URLs. **Сбросить** or changing stage clears the
search. Excel and sequential review apply to unfiltered lists only.

Rows show the docket, participant, receipt time, current status and direct
links. Open a row for the document, field checks and recovery actions.
An inconclusive debtor match can affect several identifiers together.
Explain that once in review. Retain the individual source checks for export.
Only active processing enables the eight-second poll. Hidden tabs, focus
inside the queue and pending search edits suspend polling. Keep poll
parameters outside the search form so a new query starts on page one.
An unchanged version returns HTTP 204.

**Выбрать другой акт** starts an explicit choice on the same docket without
a date or a reprocessing request. This action is available on current personal
reviews and eligible failed imports. Older PDF generations remain under **Прочие**.
**Отложить с правками** keeps edits without
approval and skips the task for this session (up to 100 recent holds).
Open the row directly to finish it. A blank personal INN allows deferral,
local approval and submission. A supplied INN must pass validation. TEST
checks the isolated registry for namesakes when either card lacks an INN.
A new person with direct submission
available offers internal save or SRO submission followed by the next task.
External submission proceeds in the background. Check the queue for the
confirmed result. An uncertain enqueue keeps the operator on that task.
The receipt row links to the reviewed card and a unique assignment by source
task. A one-time notice links back after advancing. Only confirmed internal
or TEST saves get a success check. On a different review task the heading
identifies the newly opened act and the checklist belongs to that act.
Saving locally from a registry or file review opens the resulting card.
A conflict stays on the task.

**Ошибки** distinguishes recognition problems from SRO results needing reconciliation. **Разобрать ошибку**
opens the source alongside recovery actions. After checking the PDF, retry
the stored document, correct the first-page date when prompted, select a
different act in KAD or open manual card creation. A retry
checks the stored hash and preserves the source and parent task. It can incur
recognition costs. Duplicate submissions resolve to the same attempt. An older
failure moves to **Прочие** when the employee receives a newer attempt.
**Закрыть ошибку** moves just that employee's failure to **Закрыты**. Manual
card creation is independent and never closes a failure automatically.
These controls do not resolve uncertain SRO writes.

**История загрузок** is the shared file history reached from **Сверка** or
**Общая загрузка**. It lists manual receipts for all employees. **Открыть
документ** opens one verified file directly with a link back to history.
**Открыть задания** selects the operation for several files. **Вся партия** opens its exact parent batch
when available. Only a selected intake loads the task dashboard. Search never
loads an office-wide review table.

The worker can search SRO for a possible duplicate using the active
employee session. It checks INN when supplied and falls back to the name.
Name matches alone never establish an existing identity.
Encrypted hints expire after one hour and are scoped to the employee,
external session, principal and task snapshot. Hints never authorize Add or
Save. The submission repeats identity checks even after a clean search.

Recognition proceeds on the server after each PDF is accepted. New common
uploads stop at field review. Older batch previews retain their recovery
actions. **Общая загрузка** handles file and folder input. The registry
drop zones remain shortcuts for file intake. A failed KAD transfer can
hand off a comparison request to general upload. A manually selected PDF
keeps its own receipt. On small screens open **Разделы** to change sections.

On desktop, select a name, case or date column in the debtor or assignment
registry to sort the visible page. Select it again to reverse the order and
a third time to restore the server order. Search and state filters apply to
the registry. Pagination continues to use the original server cursor.

In recognition-only batch results, filename and state filters appear at
eight files. A refresh preserves the filter and unchanged file rows.
Folder counts reflect the entire batch, even when viewing a single folder.
Only documents requiring an employee decision show a role check. The
separate external-action workflow keeps selections visible and rebuilds
controls from current eligibility. A rejection stays visible in the history.

Both debtor registries accept pasted images, dropped files and a file picker
directly above the list. Each selection starts recognition immediately.
Up to three outstanding files link directly to the documents for review.
Larger sets show one summary linking to the batch. Pasting into search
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
**Юрлица и ИП**. A **Сверить поля** link opens the source review and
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
After a local review, the original task shows the values at approval.
Edit current values in **Карточка должника**. A pending assignment, an
available SRO action or a recovered edit can still require the review form.
For a file import, open **История загрузок** and **Открыть задания**.
Use **Отклонить…** on the row and confirm to return to the same list.
For KAD, first open a pending personal act. **Отклонить…** opens a separate
confirmation with access to the original. Rejection closes that shared task
for every employee. The server rechecks the receipt, active version and
review snapshot under the task lock. The original and history remain in
**Закрыты**. Use **Отложить с правками** to pause personal work instead.

In a person card, **Сохранить и выйти** saves the edits and returns to the
registry.

## Appointment drafts

In desktop KAD person review, **Сохранить и открыть назначение** confirms
the debtor and opens the assignment for that act, including a staged draft.
Expand **Назначение по этому акту** and check the operative part when the
assignment basis was not recognized. Other reviews offer **Подтвердить и
подготовить назначение** where applicable.
The assignment waits for office data and can be resumed from the assignment
list. The name and row open the assignment by ID, including when several
acts share a debtor. The separate batch link opens the batch. The debtor
card is available from the editor header. Expand **Задания и папки дела**
for linked tasks and case folders. On an appointment linked directly to a KAD source run, **Сохранить
и выйти** returns to the focused docket field and shows a one-time saved
indicator. Manual appointments and
legacy sources without a run return to **Назначения**, where **Продолжить
заполнение** reopens the saved record. **Завершить
назначение** validates the required data and leaves the completed form open
for review and court package preparation. See [Internal appointment preparation](APPOINTMENTS.md).

Choose **Открыть комплект** on the saved assignment to attach the official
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

For a new person card, review the original and the editable fields together.
**Сохранить у нас** keeps the result internal. In sequential review the
next pending act opens automatically. **Сохранить в СРО** authorizes a single
submission of these values, including corrections. This also stores the
reviewed internal card. No screenshot confirmation follows. Recognition,
opening a task and internal approval alone cannot authorize an external Save.

The submission requires a complete person review, address type when an
address is present and an active SRO session. Without INN, search the
reviewed name before Add. Only a completed search with an explicit empty
result allows Add. Stop on any namesake, incomplete response or unresolved
same-name submission. A verified INN and name match returns its link
unchanged. Add may leave a technical blank even if later steps fail.
Bind its GUID to the employee, external session, approved values and internal
revision. Commit the one-shot claim before the first nested or main Save.
Verify the saved fields and address on the same record before publishing
the link. A timeout after the claim requires read-only reconciliation.

A standalone internal card or assignment creation may recover once from a
database disconnect, serialization failure or deadlock. Recheck the current
employee and use the original receipt key and payload. This path excludes
combined edits, source approval and submissions to SROArbitr.

Card delivery uses a unique RQ job ID within one enqueue call. After a lost
Redis acknowledgement, check that job, its worker function, arguments and
state. Retry admission only after an absent job, using RQ atomic uniqueness.
An uncertain queue read stops delivery recovery. The worker must still
claim the employee decision before browser work.

A direct submission retries one interrupted registry search before arming Add.
After observing a candidate, never restart the search on a path that can
authorize Add. A later empty response cannot override an earlier match.
See `tests.test_sro_preview_worker` and `tests.test_legal_card_adapter`.
On transient response loss after a consumed top-level Save to an owned
person or company GUID, continue to the same mandatory field and address
checks. Only the exact readback GET can repeat. Never retry the nested
address write or top-level Save. See `tests.test_queues`,
`tests.test_sro_mutation_guard` and `tests.test_legal_card_adapter`.
A timeout or an unreadable page cannot revoke the Office login. A completed
HTTP 200 response with the visible login form on the configured SRO origin
can confirm session rejection. **Попробовать снова** renews only the same
employee's unchanged approval after a pre-Add failure or expired unclaimed
delivery. The new nonce invalidates older queue messages. For older failures
without an Add marker, first confirm that no technical blank or record remains.
A committed Add claim or any Save uncertainty excludes a new submission.
Personal KAD reviews advance on confirmed delivery, including redelivery.
See `test_person_submission` in `tests/test_workflow_concurrency_postgres.py`.

Earlier manual submissions still require the decision on their own preview.
The optional debug desktop handoff uses a separate Chrome session and a
detached, non-submitting preview. SNILS remains excluded from the staff form
and person handoff. Assignment and company workflows have separate controls.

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
in application settings. `SRO_LOCAL_PERSON_WINDOW` defaults off. Explicitly enabling it in debug mode selects the Chrome handoff and disables direct submission.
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
  Cyrillic subsets and the OFL notice. The build uses Tailwind 4.3.0, Basecoat 1.4.6,
  Lucide 1.92.0 and Fontsource Inter 5.3.2. The browser requests local assets only.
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
`test_metrics_use_first_act_receipt_and_distinct_review_deltas`. Keep the first
test receipt inside the seven-day window and outside the last 24 hours so
clock adjustments cannot move it across the upper bound. A rerun today must
not move that act into the 24-hour report.
