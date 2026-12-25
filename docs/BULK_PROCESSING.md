# Bulk document processing

This guide describes the local staff workflow for uploading court documents, checking extraction, and preparing internal debtor cards. The workflow does not create or change records in SROArbitr.

## Registry upload

In **Физические лица** or **Юрлица и ИП**, drag files into the area above the
list, paste an image outside a text field (Ctrl+V or Command+V), or use
**Выбрать файлы**. Each file is a separate document. A selection starts
local OCR immediately using the shared upload receipts. Opening a registry
does not determine the debtor type. The original and extracted data are
available through **Проверить данные**. Above three outstanding files, use
**Открыть результаты** on the batch summary to review individual documents.

The browser profile retains pending batch IDs per employee and registry.
Opening the same registry in another tab resumes the list. An old tab
imports its previous session IDs into shared storage the next time it
loads the registry. A file leaves the list after explicit rejection or
when its exact task has a reviewed internal card, even while an external preview is pending. Other
files in that batch stay visible. Open **История загрузок** from **Сверка**
or **Общая загрузка** to find every accepted file.

For an interrupted batch, **Выбрать те же файлы и продолжить** checks the
original order, names, sizes and hashes before sending missing chunks.
Dismissing a batch removes it from the browser queue. Its accepted
files remain in the upload log.

### Interrupted transfers

A disconnect can occur after a commit. The browser looks up the original
employee request key, checks the returned digest and ordered manifest and
continues with the original chunk boundaries. Resuming an explicit shared
batch checks its ID and manifest instead. A missing registration response
never triggers a second registration in the same attempt.

For each missing chunk, read back the batch after an interrupted response.
Check earlier operation IDs before accepting a receipt. Only an explicit
gap after a transport interruption or selected transient status allows one
automatic replay of the identical chunk. Stop on ambiguous receipts.
A missing or partial batch action response blocks resubmission pending
a fresh status check. See `tests/test_upload_batch.mjs`,
`tests/test_mixed_batches.mjs` and the registry browser test in
`tests.test_assignment_drafts`.

## Folder upload

In **Общая загрузка**, use **Выбрать папку** or drop folders into the upload
area. The browser reads supported documents in subfolders, reports skipped
formats and applies the same per-file and batch limits as file selection.
The selection is submitted with the existing upload button. Each file
occurrence retains its original name and position. Relative paths determine
the order in the browser and are excluded from the upload. Reselecting the
unchanged folder can resume the same batch. **Открыть результаты** opens
the accepted batch. Use **Сверить поля** to compare recognized values and
their source marks in the document review.

The authenticated results page includes the first list in its private,
non-cacheable response. Keep field text inside the document review.
Visible recognition lists poll every three seconds while uploads or OCR
are pending and every thirty seconds for subsequent staff decisions.
Returning to a hidden tab refreshes it. Folder counts cover the full batch.

## General upload and resume

1. Open **Общая загрузка**. Select PDF or image documents, or drop them into the upload area.
2. The browser submits bounded chunks sequentially. New shared batches use two files per chunk (or a lower configured server limit); existing manifests retain their original chunk boundaries on resume. Default server admission allows up to 100 selected files, 20 files per request, 25 MiB per file and 100 MiB per selection. Deployment settings govern server limits; the selection limit cannot exceed 100 files.
3. Keep the same browser tab/profile and user when resuming an interrupted identical selection. The browser retains its upload identity and confirmed operation IDs for that ordered selection. It tries persistent site storage, then tab storage, then memory for the open page. If only page memory is available and the response is unknown, keep the tab open until you have checked the task list; the page displays this reminder. Return via **Незавершённые загрузки** for incomplete plans or **История загрузок** for accepted work.
4. Use the task counters and status filter to monitor the selected intake. It refreshes while any selected task is queued or processing. A completed upload can still have tasks awaiting human review or marked failed.

For one accepted file, **Открыть документ** opens its review. For several
files, **Открыть результаты** opens the corresponding batch. Both use server
receipts. Ordinary uploads stop at recognition and staff review. Only unfinished
transport plans appear on the upload page. Completion removes the recovery
entry while retaining access to all accepted work through history.

**Сверка** opens the employee's [KAD queue](KAD_HELPER_ADMIN.md).
**История загрузок** opens the shared history of manually uploaded files.
Each manual upload row identifies one exact accepted
upload operation, its submitting employee, receipt time, source filenames, and
current task states. **Открыть документ** goes directly to the task for a
single verified upload receipt. **Открыть задания** opens the selected
operation for multiple files or ambiguous provenance. Opening either link
does not submit files or start OCR. Both
histories display receipt times in the employee's device time zone and retain
the original time and offset. A history row represents one accepted request
and may cover only part of the original file selection. Separate operations
remain separate even when names, bytes, or case numbers match.

For a batch receipt, **Вся партия** opens the parent batch. It follows each immutable chunk receipt to its own exact intake
operation, shows the accepting employee and planned filenames, and links to
that operation's task dashboard. Missing chunks are listed separately and do
not have task links. Opening this page creates no tasks, receipts, OCR delivery,
or recovery request. The continuation link preselects that exact batch on the upload form; staff
must provide the complete original file selection and explicitly submit it. No
files are submitted by opening the link, and accepted work remains visible while
the batch is incomplete.

For a fully accepted shared batch, staff can explicitly choose **Повторить
обработку**. This creates a new immutable batch plan linked to the selected
parent and copies its exact ordered file manifest. The plan creation itself
does not create operations, tasks, receipts, OCR delivery, or SROArbitr effects.
The work page links each child chunk to the original operation at that same
chunk index, and the parent page lists its repeated runs. To run OCR, staff
must then open the child plan, select the full original files in order, and
explicitly submit. A tab-scoped idempotency key makes a retry after a lost
response return the same child; different explicit choices create separate
children. Incomplete batches use their existing resume flow before reprocessing.

When an accepted upload operation still has tasks in the **принят** state, an
employee can expand **Если обработка не началась** and choose **Вернуть в
очередь** on that exact history row.
The service serializes requests for the operation, records the requesting
employee, and restores or reuses the durable OCR outbox intent for existing
queued task IDs. It sends no file bytes and creates no task or document. It
does not explicitly lock task rows; intent creation commits before dispatch,
and a durable delayed intent is kept if an active worker skips a locked task.
The dispatcher checks current task state and active Redis deliveries; active
or unreadable queue state keeps the intent pending for a bounded retry. The
page distinguishes confirmed queue admission, a saved request whose admission
is still pending, and tasks that already advanced so no new delivery is
needed. Eligibility follows the exact immutable upload/batch receipt for each
task, so reuse of one content-addressed document does not make a KAD, mailbox,
or folder occurrence eligible. The canonical document source stays unchanged;
historic KAD operations and tasks that have already started, failed, completed,
or otherwise left the queued state are not eligible. This recovers lost queue
delivery for untouched eligible uploads; it does not restart OCR or reconcile
a worker that already entered `recognizing`.

Transport retries for an identical request reuse its intake identity. Changing file contents or ordering creates a different request identity. After selecting files, use **Параметры загрузки** to request a new processing run. That choice resets when the server identifies the plan. **Повторить обработку** on a completed batch is a separate linked run. The upload control requires any previous matching upload to have a confirmed operation ID; an unknown previous response must be reconciled in the task list first. Reprocessing creates new tasks and does not clear debtor-card duplicate checks. Content-level document reuse does not mean semantic deduplication: separately uploaded copies, renamed documents, or documents describing the same debtor may create separate tasks. The system flags some matching debtor identifiers for review, but staff must check those cases.

For operations with failed tasks, **Ошибки распознавания** opens a receipt-scoped history. It follows each exact intake item through its original task and linked retry children, showing task states and who requested each retry. The chain opens in pages of at most 20 attempts with an explicit continuation link, so older attempts remain reachable without loading an unbounded history in one request. A retry is offered only for a task with the exact confirmed OCR-failure witness and a verified original artifact; the existing retry endpoint rechecks both before creating a child. An existing child remains visible and prevents a duplicate retry from its parent. The history is read-only until an employee explicitly requests one retry. It does not merge attempts by filename, shared document hash, or case number, and child tasks remain outside the original operation's review counters.

When a retry finishes in `needs_review`, the operation history also offers a separate **Проверить результаты повторов** queue. It lists only exact retry children in that state, paginates them, and opens the regular review form with an explicit OCR-operation navigation scope. Save/approve and next-result actions validate that scope again against the child, source operation, receipt and document. A stale-edit recovery keeps the same scope. When no eligible retry result remains, the reviewer returns to the receipt attempt history; parent failures and unrelated upload tasks are unchanged.

The KAD helper identifies an act by the employee-selected PDF URL and its KAD
card URL. Another employee who selects the same source with identical bytes
can reopen the existing task. A different selected PDF in the same case keeps
its own history, even when its bytes match. A fresh selection that returns
different bytes at the same URL creates a linked review. Explicit reprocessing
can create a linked review of the same bytes. An exact request replay must
match the original bytes and source metadata. Staff choose and review the act.

When staff select a PDF for a date check, an explicit full-text date can
confirm the request if it comes from the current first-page caption, agrees
across readings and belongs to the same docket. A different announcement date
cannot pass as the full-text date. The act still needs staff review.

After a KAD act-date mismatch, enter the date from the first page and use
**Проверить сохранённый PDF**. This creates a linked review of the verified
original file without contacting KAD. The first-page and docket checks still
apply. Repeating the same correction reopens its review. When the saved
chronology assigns the entered date to a different PDF, choose the correct act
in KAD.
After a newer review is opened for the same selected act, the earlier failed
review links to that latest task. The original PDF and failure remain available.

Open **Общая загрузка** in the same tab after entering a single KAD docket,
or follow a selected act's failed-transfer link. One accepted PDF can then
show the requested case and date beside its review. The comparison stays in
the initiating employee's tab and uses the exact upload receipt. After OCR it
points to missing or differing fields. Review values and document provenance
come from the uploaded PDF and the employee's normal confirmation.
From that warning, **Загрузить другой PDF** restores the same request and
focuses the file picker in the current tab. The employee selects and uploads
the replacement, which receives its own review when its bytes differ.
Use **Отклонить…** in the operation worklist to close review of a wrong PDF.
Rejection releases the INN reserved by an untouched OCR candidate. The original
PDF, extracted fields and staff audit remain available. A separately saved or
confirmed card keeps its identity. The replacement link still restores the
request in the initiating employee's tab after rejection.
The schema upgrade also releases older reservations when the original rejection
has a recorded employee, the OCR candidate is untouched and no assignment
uses the task or candidate. The existing card revision records the release.

Upload retry metadata stores file hashes and opaque request keys, not file contents or OCR text. Confirmed retry history is bounded to 100 old chunk entries; unresolved entries are retained so a retry cannot accidentally create another operation. If local storage is unavailable or full, the uploader falls back to tab storage and then page memory instead of blocking before sending files. If the page-memory fallback is active, keep the page open until the server confirms the result.

## Extraction and review

OCR and extraction run locally. A clear, high-confidence person debtor match can prepare an internal debtor-card draft. Preparation is not approval and does not contact SROArbitr. **Нужна проверка** includes automatically prepared cards that still await source review. **Карточка проверена** lists work with a reviewed card once source review is recorded.

A personal bankruptcy decision can offer missing identifiers and a complete
address in **Реквизиты из резолютивной части**. The operative occurrence must
agree with the displayed person's name, existing requisites and the source case.
Verify the indicated PDF page, then use **Подставить в пустые поля**. The copy
applies to the current form, checks for intervening edits and requires normal
staff confirmation to persist. It does not qualify the act for automatic card
preparation or change external preview eligibility.

OCR subprocesses default to `OMP_THREAD_LIMIT=1` unless explicitly overridden. This bounds per-process threading; it does not establish a safe worker count or capacity target for another host.

Open a task and compare its extracted fields with the source document using **Download source document**. Correct the fields before approval. For a task with a prepared internal card, open that card to inspect or correct its values; saved corrections advance its version and retain an attributed revision history. If the identifier matches an existing draft, the task remains in review and the interface reports a possible duplicate for staff investigation.

Use **Confirm** after checking the task fields. It saves the corrections, records the staff approval, and prepares an internal card as one operation. A stale page is rejected; reload and review the current values before retrying. If a duplicate conflict is reported, the submitted corrections and approval are retained on the task for follow-up, while no second card is created.

Use the return link above the document to leave review. A locally confirmed
task links to the current card for edits. An active assignment or SRO action
can require a separate check. Screenshot decisions keep their own workflow.

When a task rooted in an upload/batch receipt has an initial confirmed OCR
failure, staff can select **Повторить локальный OCR с исходного документа** on
its review page. The action verifies the retained source bytes and exact
immutable failure record, then creates a clean child task with an attributed
link to the parent and the same source occurrence. The failed parent and its
history are retained;
the retry does not create another upload, receipt, or document and does not
copy recognized fields, corrections, approval, or SRO execution state. The new
task uses the normal local OCR queue and opens in the ordinary review flow.
Later confirmed OCR failures can be retried from their own child task, forming
an attributed chain. A stale failure, missing/changed source, KAD operation, or
task with prior SRO/preview execution is not eligible. A retry remains pending
for automatic queue-delivery recovery if Redis admission is temporarily
unavailable; staff can follow the parent/child links to see each attempt and
who initiated it. This is synthetic verification evidence, not office OCR
accuracy or staff acceptance.

When staff open a task from an intake worklist, the review retains its operation
scope, but the single **Confirm** action opens the internal card rather than
advancing to another task. **Cancel** returns to the home worklist. Existing
prepared or reviewed cards reuse the same combined confirmation route; a reviewed
card with conflicting values is not overwritten. A conflict rolls back the
combined operation and shows submitted values for recovery. Duplicate-card
handling retains its existing behavior. These UI actions do not approve another
task, combine documents, or launch external form preparation automatically.

## Operational limits

The dashboard displays tasks associated with the selected intake operations, across staff accounts. The filter links show counts for the complete selection and highlight the current filter. Queued, processing, reviewed-card, review, failed and other categories are exclusive. When any task is queued, the dashboard also shows the age of the oldest queued task measured from task creation. This is a durable staff-facing wait indicator, not exact Redis queue age, a configured alert threshold, or an SLA.

Task-list next/previous links use the immutable task creation time and ID as a keyset cursor. They depend on whether matching tasks remain on each side of the visible rows, even when the status filter shrinks to one page. The displayed page number remains approximate as tasks change status. Intake and status filters are preserved by navigation and background polling. Refreshes also keep keyboard focus on a filter, page link, or review link when the same control remains visible.

The indicator was also exercised through the staff upload flow in Chromium against a fresh synthetic PostgreSQL/Redis runtime. The upload was accepted, the queued count and age appeared, the existing status-list poll refreshed the fragment, and the database task remained queued with its matching OCR delivery. The reproducible local check is `scripts/dev/nightly/verify_worklist_queue_age_browser.py`; it requires an explicitly empty private environment file and loopback-only disposable services and does not run an OCR worker.

The configured file and byte limits are request guards, not throughput guarantees. No performance target or service-level guarantee is implied. For a reproducible local check, run the full verifier, which creates and checks its own disposable PostgreSQL identity before enabling integration tests:

```bash
MIGRATION_DATABASE_URL='' bash scripts/dev/verify.sh
```

Never use real client documents, identifiers, OCR text, or a live SRO account as test input.

## Isolated OCR worker concurrency

The development worker launcher defaults to one RQ worker and accepts at most four. More than one worker is admitted only for the `ocr` queue when durable OCR task leases are enabled; mixed queues, SRO queues, disabled leases, and out-of-range values are rejected before schema or Redis access. Parallel workers use RQ's worker pool. This setting does not change the service worker configuration.

On the isolated 12-core, 24 GiB host, four OCR workers were the best-performing configuration among those tested (1, 2 and 4). The four workers' sampled peak combined RSS was approximately 1.5 GiB. This is a local synthetic workload observation, not a server recommendation or capacity guarantee.

Only run the command below after verifying that the process points to an isolated local database and Redis, OCR leases are enabled, and the database is at the exact current application schema revision. The launcher repeats the schema and Redis preflights before starting:

Reconcile queued/started work first and stop older unleased workers before changing lease mode. Never mix unleased and lease-aware workers against the same queue.

```bash
OCR_TASK_LEASES_ENABLED=1 .venv/bin/python scripts/dev/run_worker.py --workers 4 ocr
```

Do not use this command against the office service or to change its worker count.
