# Internal appointment preparation

`AssignmentDraft` is a separate record linked to a reviewed
`DebtorCardDraft`. Several acts may concern the same debtor or case.
The exact source task is the idempotency key for a source-linked appointment.
For KAD, staff working on different runs of one selection also serialize
creation by the selected PDF occurrence. Reopening across runs requires the
same document, chosen card, docket, act date and current approvals. An edit
in progress on the earlier act or appointment requires fresh review. Another
selection in the same case remains independent, even with identical bytes.
An unresolved source without identifiers offers a link for comparison only.
Rejected tentative debtor work and untouched rejected applicant drafts can
yield to a new run. The old records remain available for history.

## Starting from a registry debtor

Use **Найти должника в СРО по ИНН** from a standalone appointment.
Select the entity type and look up its INN. Office checks for a local card
of the same type before and after the read. An existing card opens for review.
Otherwise the staff session reads one exact native suggestion and rechecks
the INN on its card. People and sole proprietors use the person register.
The employee chooses the role. The lookup cannot establish entrepreneur
status. Companies use the firm register. Ambiguous matches stop the lookup.

Review the suggested fields and confirm the internal card before choosing
**Создать назначение**. Lookup creates no record or receipt. Submission
resolves the identifiers again against the reviewed values. Source-bound
OCR and KAD appointments retain their own debtor selection and checks.

## From uploaded act to pending assignment

Upload the act in the office workspace and open the OCR review. For a person in
normal mode, save the reviewed card internally or in both the office and
SROArbitr. After verified SROArbitr readback, **Создать назначение** opens an
assignment in **Требует заполнения** linked to the exact source task and debtor.
A repeated click opens the same assignment. The internal card editor also offers
assignment creation. Other review modes retain **Подтвердить и подготовить
назначение** where applicable.

Check the case, act date and court. **Осталось заполнить** links directly to
empty required fields and follows in-progress edits and the selected mode.
If the server rejects an attempt to finish, the links follow the values
returned for correction. Keep a next hearing date when the act gives one.
Select a practitioner from the office catalogue and enter the outgoing number
and protocol details. Partial changes can be saved. **Завершить
назначение** checks the required fields and moves the assignment to **Готово к
сохранению**. The refusal mode uses the same action with its existing refusal
rules. These steps persist internal office records.

A browser-imported KAD act selected by exact date can stage a local person
card and linked assignment together. This requires a role-bound identity and
validated INN under the existing automatic card preparation policy. The OCR
task stays in review and the appointment awaits information. Confirm the
debtor from the source task before editing the appointment. The same imported
source reopens the existing task. The workflow retains uncertain identities
for employee review and the usual one-action handoff.

An undated search with one visible PDF can also stage these two drafts after
the application confirms the same docket, a first-page order title and
printed date in the same text variant, a compatible chronology date when
present and a role-qualified person. This is general preparation for review.
It establishes neither an appointment decision nor an external entry.
When the appointment proposal is missing or conflicts with the named debtor
or act date, the KAD review asks staff to inspect the operative part. This
also applies to a dated staged draft or a matching reviewed card. The prompt
reflects the displayed review. Saving rechecks compatibility and discards
incompatible applicant and hearing suggestions.

When no draft was staged, **Создать назначение** on the reviewed KAD person
card starts the first office assignment with the source PDF, case and act
date. A completed desktop blank preview preserves that local handoff only
while the approved values, bound card and debtor details still match. An
in-progress or failed blank requires resolution first. The desktop preview
does not confirm an SROArbitr save. Staff can complete the entire internal
workflow without opening a blank.

On the KAD desktop the direct action submits current review edits with
the approval. For a Chrome blank with no staged assignment, the return
action binds the reviewed source, approver, debtor and revision across
the preview status change. The server locks and rechecks the completed
blank and its exact original card. Changed records require fresh review.

If the approved act matches one reviewed debtor by validated identifiers, the
review shows that card and lets staff start the assignment from the current
act. The server rechecks the approval snapshot and debtor identifiers during
the link. The existing card stays intact and a repeated submission opens the
same assignment. Conflicting identifiers require manual review.
When staff finish an office assignment linked this way, the server checks
the current approved act and the current debtor identifiers again. If they
no longer identify the linked card, the assignment stays at its saved state
and the form keeps the submitted values for correction.
If the exact PDF arrives both through KAD and as an upload, the two receipts
remain in history. After review, **Открыть назначение по этому PDF** opens the
one existing assignment when the debtor, case and act date agree. Several
existing assignments or conflicting particulars require staff reconciliation.
Reprocessing the same KAD PDF also offers the earlier confirmed handoff when
it is the sole assignment in that source lineage for the verified case.
Finishing a KAD office assignment checks the case and act date against its
current approved source. Correct these fields in the source review if needed.
The linked act opens one page at a time in the assignment form using the same
local, authenticated preview as document review. Switching acts for comparison
keeps unsaved form entries. The exact original remains available to download.

## From act to draft

1. Open an OCR task that has a source-supported case number, act date and
   operative appointment event. Choose **Выбрать проверенную карточку для
   назначения** and select a reviewed debtor card. The search starts with the
   debtor name from the act when its reading is sufficiently clear. Staff can
   edit the search or choose **Показать все карточки**. Legacy applicant-origin
   drafts keep the applicant visible and use the debtor name for the search
   when it is available. Both flows require an explicit choice before linking.
2. Check the case number and act date. **Найти суд по делу и дате акта** uses
   the named issuer from the matching source act first and then a local court
   prefix catalogue. The prefix identifies the docket court and can differ
   from the issuer of an appeal or other later act. Check the result against
   the document. An empty court field takes the lookup result. Replacing an
   existing court requires staff to choose **Подставить найденный суд**. The
   editor can suggest a document region. Staff choose the region on the form.
3. Check the next hearing date and any separate applicant. A debtor petitioning
   for their own bankruptcy appears only as the debtor. An explicit debtor
   label can follow their personal details in the same filing clause. The hearing
   date comes from the current operative clause. The debtor and practitioner
   names found in the act remain visible as source evidence. Select a specific
   practitioner from the private office catalogue. Search results alone
   never establish a link. In a text-layer decision with a verified caption,
   an explicit report hearing can follow a practitioner registry clause with
   an unclosed organization name. The hearing keeps its literal span.
4. Enter the outgoing number allocated on the office list for this act. Enter
   the protocol number, item and date in their own fields. Saving binds the
   outgoing number to the selected debtor card in this assignment. Search
   by this number in **Назначения**. Check the docket and act date and
   select the debtor name or row to reopen that exact assignment. The
   debtor name in the editor links to the separate debtor card.
   In an editable assignment, type at least two characters in the incoming
   or outgoing number field to search the corresponding SROArbitr journal.
   Refine the number if the journal returns its limit of 20. The arrow opens
   the original. Visible rows are checked in small batches. Green indicates
   matching evidence. Incomplete matches require staff review. Conflicting,
   unlinked or unreadable rows cannot be picked. Click the row or use the
   arrow keys and Enter. Manual number entry remains available.
   A pick pins the exact journal ID, registration, date and number when
   saving the draft. Changing the number, docket or act date clears the
   selection. An expired selection must be made again. Transfer rechecks the
   pinned record in the native selector before use, even for repeated numbers.
   Searching or picking alone never creates a document or submits the form.
   Keeping a saved outgoing number while changing the case or act date requires
   confirmation for the new particulars. A newly entered number saves with the
   current case and act details.
   In SROArbitr, the arrow beside the number opens its **Исходящие** record.
   Staff can copy the saved name from the editor for that record's **Должник**
   field. Copying is available once the assignment edits have been saved.
   In **Сведения из акта**, a page button opens the corresponding page of the
   linked PDF when the captured value still has matching source evidence. It
   remains disabled while viewing a different act from the case package.
5. Choose whether to present a candidate or record a refusal. A normal draft
   retains the hearing date. A refusal records
   `Отказ`, marks refusal and archive, and clears the saved
   practitioner, practitioner appointment date and next hearing. The refusal editor hides the practitioner,
   hearing and comment controls. Switching back before submitting restores
   the entries held in the form. The source hearing remains available for
   document preparation and comparison.
6. Save the internal draft and choose **Открыть комплект** beside the assignment
   heading. Upload the official forms and review their PDFs against the
   assignment and original act.

An employee can also start at `/assignments/new` without an act. Only
confirmed case and court values can carry over from the selected debtor
card in that workflow. Partial drafts can be saved. Source-task actions use
the current review token. Updates keep actor-attributed revisions and reject
stale edits.

Saving the internal draft has no external effect. On external submission the
publication choice **Публикация в СРОАрбитре** controls the native checkbox.
Both modes retain the staff default **Да** unless **Нет** was chosen. Changing
modes preserves this choice. Check it before submitting. The
[vendor integration guide](https://sroarbitr.sro-service.ru/docs/#/api)
describes this flag as eligibility for external publication. It does not
guarantee that other side effects such as notices are disabled.

The assignment list can filter by **Точный исходящий номер**. If several
assignments carry that number, the saved case and act date identify the intended
record. The status filter and page links also apply to that lookup.

## Court package

For an appointment, the package expects the protocol extract, the cover letter
for the selected region (standard, Dagestan, Krasnodar or Arkhangelsk), the
practitioner eligibility statement and the signed consent for this case. A
refusal has its own extract and letter. After a successful assignment Save
and readback or a verified match in SROArbitr, Office requests the two
unnumbered forms in the background. The job checks the employee session,
saved scope and exact verified card URL. It fills empty slots only, leaves
files pending review and never sends files. A confirmed candidate Save can also
start one eligibility export, including when the same employee first confirms
an uncertain Save through reconciliation. Both unnumbered forms must be current
and each must have an unambiguous case match or staff review. If a download
fails before any number is reserved, **Сверить сохранение** can resume the
original request for ten minutes after a directly confirmed Save. This
requires the same employee, session, appointment and debtor revisions,
verified URL and bindings. Rechecking does not extend the window. The first
exact reconciliation of a lost Save response can start collection once,
but cannot open a continuation window for an earlier session.
Reviewing a form during printing may advance its version once if the stored
source and PDF are identical. Replacing either file, suspending the receipt
or changing the case blocks completion. A historical match, preview,
training session or refusal cannot trigger that export. The server reads
the proposed first number and count after selecting the exact template.
It accepts one copy with a positive integral number of at most nine digits.
It never increments a repeated proposal or substitutes another number.
The assignment and number must both be claimed before dispatch. A collision
leaves the other forms intact. If a request may already have reached the
vendor, reconcile and attach the original without reprinting.
Closing the browser does not cancel the server request. The package checks
local progress for up to ten minutes and shows new files as they arrive.
Edits stop automatic refresh. If interrupted, use the package to retrieve
missing forms without repeating Save.
In **Получить формы из СРОАрбитр**, select the extract, the configured cover
letter, or both. The office uses the employee's authenticated SROArbitr session
to find one saved appointment for the exact docket, rechecks the card,
party and document IDs, act and protocol and requests the corresponding **Печать документов** forms. The office
imports the originals for staff review. If the appointment cannot be uniquely
identified, use its existing print menu and upload the originals manually.
A present file for the current document scope remains in the package.

The print menu distinguishes candidate and refusal forms and lists one shared
cover for Krasnodar, Dagestan and Arkhangelsk. If no eligibility request has
been dispatched, staff can enter an independently allocated first number
and copy count in the eligibility slot. These are separate from
the outgoing document number. A single registration row, verified name and
register number, exact template **информация о соответствии_1л** and matching
posted values are required. The server imports the returned original and
prepares a PDF for review. A direct download and an explicit same-site
export link are supported. Keep the card link and manual upload for operator
reconciliation. An invalid number range can be corrected in place before
any print request is admitted. Never repeat a numbered request with an
unknown outcome.
Add the signed consent separately.

Current files can be downloaded directly in the package, including pending files
for review. In browsers supporting the directory picker, **Сохранить в папку**
writes available current originals, PDFs or both directly into a staff-selected
directory on explicit request. An existing filename stops the export. Other
browsers retain individual downloads and ZIP. No directory handle is stored.
When every current SRO form has an original Word file, the working ZIP
stores the actual DOCX files under `Word/` and the corresponding converted
files under `PDF/`. A candidacy has three pairs and a refusal has two.
The link pins the draft and all form versions and scopes. A stale link
requires a refresh. Pending pairs are available for inspection. Never
reconstruct a missing original from the PDF. The signed consent remains
separate. See `tests.test_assignment_documents`.
The separate reviewed forms ZIP contains the three reviewed PDFs without consent.
The complete ZIP still requires all applicable checks, including current consent
for candidacy. Refusals use the two-document package.

### Submitting one person card

On the server with recognition-only and existing-card test modes off, the approving
employee selects manual (default) or automatic for one reviewed person task.
The local debtor and request commit before delivery. Only the same unclaimed
request can be redelivered. A list search must finish before reading the results.
Name and action links may share one GUID. An exact identification by full name
and INN leads to that existing card without editing it. Ambiguity stops Add.

Manual mode shows up to two cropped screenshots in Office for ten minutes. The
album opens on the filled General panel in SROArbitr. An ordinary address image
displays the fields prepared for transfer. A qualification run can use the native
Contacts address editor on a single authorized manual continuation. The web and
worker must agree on `SRO_NATIVE_ADDRESS_PREVIEW_TASK_ID` and the task must own
the exact technical GUID. While General is blank, Office opens the editor, fills
and reads back its fields, takes the screenshot, and cancels. A fresh readback
confirms an empty address list before General is filled for review.
The employee can close or approve. Automatic mode requests Save after readback.
Both verify the source, employee session, debtor version, form URL and screenshots.
A person submission with a reviewed address requires both images for Save.
After a close or a preparation failure, the approving employee can continue
using the same technical form. Office binds this request to the previous
snapshot and the original GUID, and the worker checks the general fields and
address rows before filling. Resumed reviews require a manual decision and a
fresh check of the record immediately before applying it.
With `SRO_ADDRESS_ONLY_SAVE_TASK_ID` enabled for that task on the web and worker,
the approving employee can explicitly save the reviewed address first. The
worker reads the empty list on the same GUID, fills the entire reviewed line
in Street and checks all fields before claiming the one-shot child Save.
The native Contacts crop includes the tabs and contact details. If the exact
row appears only in the postback, the photo is for review only. A matching
fresh GET is required before committing a receipt. The General decision uses the saved-address
receipt and sends only the top-level Save. Closing the review keeps the
verified address. An uncertain address-only write blocks replay. A scoped
read-only refresh can show an exact existing row without attributing it to a
write. With both task flags enabled, a completed empty refresh permits one
explicit correction from actual to registration on the same blank. This
changes only the submission, retains the first unresolved attempt and requires
fresh empty checks before the child write. No automatic retry is allowed.
An uncertain Save remains held for reconciliation.
Opening a form may allocate a blank even on cancellation. After the committed
Save claim, the worker opens the address editor on the same technical GUID and
fills, verifies and writes the reviewed values.
An uncertain result requires reconciliation without replay. Automated checks
use a synthetic vendor.
This path does not submit an appointment or operate the numbered print dialog.

### Daily committee documents

Open **Документы за день** from the assignments list. It defaults to today's
Moscow date and shows assignments saved under the selected protocol date. Select
appointments and click **Получить выписки и письма из СРОАрбитр** to import the
available forms for review. The daily selection omits dockets with several local
appointments. Obtain eligibility statements and consent through the package.
The optional flat daily ZIP contains one checked original per form (Word or PDF)
and draft protocols. File names include the docket, assignment ID and form name.
Consent stays in the individual package. Office does not create local directories.

Create one editable DOCX draft per protocol number from the appointments with
checked extracts. Every appointment in that protocol needs a unique item number
and a current checked extract before the draft can be created. Drafts show the
case, act date, debtor, practitioner and recorded decision in item order. The
day view reads existing appointments and generates a new snapshot on demand.

Upload forms as PDF or DOCX up to 10 MiB each. Staff can select several files
from the package page and confirm the form for each. Recognizable export names
suggest a form when the named workflow and region agree with the saved draft.
Each accepted upload survives an error in another file.
If the browser cannot confirm an upload, it stops sending further files and
offers to reopen the package to check what the server saved.
The office converts DOCX on the application host with LibreOffice Writer and
retains both versions. Use
`SRO_SOFFICE` to select an installed executable, or let the app find
`soffice` on PATH or in the standard Mac application location. Poppler checks
and renders up to 30 pages. If the converter or a required font is unavailable,
export the form on the office workstation and upload the finished PDF. Review
each rendered page, especially after converting Word. The browser shows the
saved particulars beside the PDF. An identifiable foreign case in the PDF
prevents replacement. A candidacy or refusal extract opening with a numbered and dated
protocol heading also prevents replacement when its protocol differs from the
saved draft. The recognized extract format identifies the court order
in a dedicated table. When that table identifies the saved case, a different
printed order date also prevents replacement. Staff can compare the saved
protocol item with the original during review. The same extract table can
check the printed debtor against the linked reviewed person card. For a
candidacy, it also checks the named practitioner. A recognizable different
name prevents replacement. The supplied eligibility
statement identifies the practitioner in its first table. A different
recognizable full name in that field prevents replacement when the
assignment has a selected practitioner. Scans, case-free forms, competing
case numbers and ambiguous names require explicit verification.
The Ubuntu verification workflow exercises a synthetic extract from DOCX
upload through PDF preview, original download and the final ZIP. The local
browser drill can still exercise the PDF upload path without Writer.
After confirmation, open the next file awaiting review directly from the
checked PDF. The final checked document links to the complete ZIP when the
saved package is ready.

Attach consent as its original PDF. Staff confirm that the signed document is
for the saved case and selected practitioner, enter its signature date and
record the last valid day when the document specifies one. The review records
the employee and verification time. An expired or unchecked consent blocks
the full download. Staff can remove their confirmation if consent is withdrawn.
The package lists the last valid day for a checked current consent when staff
recorded one, including after expiry. The source file remains available for inspection.

Review applies to the saved case and practitioner for consent, and to the
saved assignment particulars and debtor-card revision for the other forms.
An edit outside that scope can preserve the review. Uploading the same original
again preserves its current review and the exact PDF that was checked, even
when the converter is temporarily unavailable. When each
required file has a current review, **Скачать комплект ZIP** downloads the separate PDFs
with stable names. The ZIP filename includes the verified docket format, saved act
date and draft number so packages for the same case can be distinguished. Uploaded
originals and converted PDFs live in private
office PostgreSQL storage, so its ordinary database backup includes them.
Keep that storage and its backups private. The application does not send files
to the court or create official forms from sample signatures or letterheads.

## Office catalogue

Set `SRO_ASSIGNMENT_CATALOG` for the application process to a private JSON
file outside Git. The file must be accessible only by the application user
(example mode `0600`), owned by that user, and at most 2 MiB. Use stable
practitioner IDs from an approved office export. Example with synthetic values:

```json
{
  "courts": {"А99": "Арбитражный суд Учебной области"},
  "practitioners": [{"id": "example-42", "name": "Примеров Иван Иванович"}]
}
```

The default court map lists 87 regional docket indices and СИП. Appendix 1
supplies the original indices, with names checked against the current directory.
[Approved court administration instructions, pages 302-306](https://arbitr.ru/storage/images/845FD849B6C4F6F9143D78C926D3D7E6_instr.pdf#page=302),
[Federal court directory](https://arbitr.ru/).

The six later indices come from cases published by the corresponding courts.
[А83](https://crimea.arbitr.ru/process/duty/deposit), [А84](https://sevastopol.arbitr.ru/),
[А85](https://dnr.arbitr.ru/), [А86](https://zaporozhye.arbitr.ru/material/399406),
[А87](https://lnr.arbitr.ru/yvedomlenie), [А88](https://kho.arbitr.ru/).

The private catalogue can supply an office override. The practitioner search
offers matches while the employee types a surname or a SRO register number
and binds the selected record only after they choose it. The draft keeps the
selected catalogue reference and the name, so similarly named practitioners can
be distinguished and case-specific consent stays tied to the selected person.
An unavailable catalogue or a query with no matches preserves the existing
choice. The staff member enters the appointment date separately from the court
act, next hearing and protocol dates. It is optional in drafts.

Use the SROArbitr register's **Export → Краткая выгрузка** for a local catalogue
refresh. Take the SRO register number and full name from the current-members
sheet, check for missing and reused numbers, and exclude former members from
new selections. A roster number alone cannot serve as a permanent identity.
Preserve established local references when refreshing the catalogue and
reconcile any changed names or number reassignments before replacing it. The
optional `registry_number` property is shown beside each search result.
The local launcher uses `.local-run/assignment-catalog.json` by default.

## Expert review

The isolated `?queue=appointments` view presents source-bound case number,
act date, court, next hearing date, debtor, applicant and practitioner.
Personal-card identifiers, addresses, judge and hearing time are outside this
appointment review. Internal office inputs and flags belong to draft editing.
The act date comes from the caption. OCR punctuation inside a textual date
does not make it a filing date. A company petition can supply separate parties
when the introductory clause names the quoted applicant and its debtor.
Court issuer captions with a clipped jurisdiction are withheld until a complete
literal reading is available. A full administrative ending on the next line of
the same physical page can complete the source span. Case prefixes do not
supply a missing suffix. An introductory named citizen filing can distinguish
the applicant from an explicitly named debtor; a bare reference to a citizen
with no verified same-person link does not identify the debtor.
In expert photo review only, the local worker can reread the upper three
fifths in color and grayscale when the full readings have no debtor. If both
readings identify the same sole citizen in the current petition with a birth
date and personal details, and no opposing party or act evidence conflicts,
the review shows that person as the suggested debtor. The field is marked as
inferred and is not an authoritative role in the internal draft or external
record workflow.
Labeled personal details with OCR spacing and address commas can remain within
that same clause. The reviewer always shows the required debtor row. Its empty
state stays outside the verdict's captured field scope and keeps approval gated.
Expert review formats bound personal names from their literal evidence spans
after role and conflict checks. It uses the installed pymorphy3 dictionary
with case and gender agreement, including supported noun-like, adjectival and
hyphenated surnames. A recognized former surname stays in the original span
and in conflict checks. The displayed name includes the current surname only.
Unresolved components keep their source spelling. A
possible alternative nominative is marked for the reviewer in the field.
This formatting does not supply identity evidence to the extractor or a
stored appointment draft.
When the court explicitly finds that the named citizen's current petition meets
Article 213.4 of the Bankruptcy Law, the introductory party and that finding
together identify the self-filing debtor. A naked citation, conflicting party
evidence, Article 213.5 in that finding, or a page break breaks that link.
An incomplete first-page photo can support a review-only debtor suggestion
when two Tesseract layouts identify the same named filer and the court describes
that filing's grounds as the debtor's under Article 213.4. The paired readings
must agree on the case and the date the person applied to the court. The
suggestion preserves the original name span and keeps approval gated.
An operative instruction scheduling a check of the petition's merits can
supply the next hearing date. A later cancellation or postponement holds
that date for review.
Approval for a hearing act requires the case, act date, explicit debtor and
hearing date. When all required hearing fields are present and the role was
proposed from a repeated filer, the reviewer can explicitly attest the displayed
debtor role using the labeled approval button. The decision records that manual
attestation alongside the unchanged proposal and original OCR source. A
practitioner-only act requires the case, act date, explicit
debtor and operative practitioner. Partial proposals remain open for a reasoned
rejection. Verdicts keep the exact displayed proposal and are office feedback,
with any omitted fields left unverified.

Import new local photos with
`.venv/bin/python scripts/dev/review-local.py queue-appointments --input PATH`.
Repeat `--input` for up to 50 originals. Identical originals retain their
queue, capture and review. The local worker opts JPG/JPEG/PNG into
`dataset_capture.py --appointment-photo-caption`. The capture requests at
most two grayscale/autocontrast reads of the upper three fifths (PSM 6 and 11)
when the primary reading has an agreed case and lacks applicant and judge.
They share the 50-second capture budget. The
`appointment-photo-caption-v1` capture records the SHA, actual read
configurations, crop and source spans. Existing full-frame evidence has
priority. A conflicting case in the crop is skipped.

An explicitly labelled two-digit case year can expand only from the matching,
unquoted act date in the same physical caption. Conflicting full or shortened
case labels prevent recovery. When the issuer heading is unreadable, the direct
issuing-judge statement immediately following the act metadata can supply the
literal jurisdiction. A former surname remains in the raw source range and
competing explicit aliases block the affected party proposal.

On Mac, missing required appointment fields can trigger a local Vision
rescan within the same budget. For a single page it reads the full frame and
an inset contrast-adjusted image. For a wide photo the Mac capture first
looks for a persistent gutter between two substantial text regions, without
using the act title to place the cut. It reads each side in color and grayscale.
The two readings agree independently on case and extracted values; the joined
evidence keeps a physical page break. A right-hand schedule requires an explicit
matching case banner on both readings and no separate act caption. An uncertain
or incomplete split holds the proposal; it cannot use the mixed original OCR
as a fallback. The reviewer displays each crop separately and retains the full
original. For a legacy or incomplete appointment capture it also checks the
original JPEG/PNG for a stable visual gutter at view time. That navigation is
available without a new OCR run or a new capture generation, and works on
Ubuntu. A visual split cannot associate case evidence with a physical page,
so source-page shortcuts stay hidden for that view. `appointment:spread`
spans address the split reading pair, not the original full-frame variant slots.
When two native right-page readings differ by one serial digit and the left
page's docket is unreadable, a bounded recovery can rectify the docket line
and read it with two Tesseract layouts. The serial and year must agree with
both enlarged left-page readings. Existing left-side court, act date and
owned debtor evidence and the right-side case banner still bind the pages.
On broad photographs with a left sidebar, a bounded pair of enlarged left
reads can recover an appointment wholly contained on the first page. The
first current petition and its immediately stated relief must name the same
debtor, and both readings must agree on the operative hearing. A conflicting
act, participant or schedule in the other readings blocks approval.
The capture records the original SHA, crop bounds and reader. A single-page
rescan only adds source-bound fields on which both reads agree for the same
case. It preserves existing proposals and checks party and schedule conflicts.
If both reads explicitly prove a self-filing, the same already extracted
person may move from applicant to debtor; an explicitly different applicant
or conflicting role evidence prevents the change.
A single-page capture also records an oriented reading order for the color
image and a separate grayscale read. Each oriented text baseline is projected
to the same left margin, so skew and line length do not swap wrapped fragments.
This fallback still requires agreement on the same case and proposed value and
checks conflicting dates, roles and revisions in the earlier readings.
If no gutter is detected, the existing bounded title-centered supplementary
read can still recover a debtor and case from one region. Linux capture
continues to use Tesseract; Linux review can project recorded Mac evidence
without re-running OCR.

The office task worker uses the same bounded caption reader when an operative
appointment act has one agreed case and a missing case, act date or debtor
field. Every accepted crop has the exact same case as the primary readings.
The extra pass may fill a missing value while retaining existing appointment
evidence. A failed optional pass keeps the primary read. Appointment evidence
can seed a manual draft action instead of starting an automatic debtor workflow.

For a separate frozen corpus generation,
`court_dataset.py capture --appointment-photo-hearing` can record one
full-frame PSM 4 rescan when the primary read has a case and one current
schedule value. The projector checks same-original SHA, case, act date when
available, and schedule consistency before using the rescan. The caption and
hearing capture modes are mutually exclusive.

## External SROArbitr boundary

From a ready reviewed appointment, **Проверить дело в СРОАрбитре** searches
the native registry with the employee's session. Only an explicit click
starts a search. The server derives the docket from the saved appointment,
rechecks the source, debtor, outgoing-number binding and practitioner choice,
and compares the saved revision before and after the lookup. The check needs
complete office fields, independently of any later official document uploads.

The client checks active and archived assignments separately. The same
number can return zero in one list and one match in the other. Use all years,
months, procedures and available types. Permit one number search postback per
list. Verify the submitted filters, replaced controls, count and case evidence.
Retain the verified card URL from the matching list. Require both lists to
prove absence and stop on multiple matches across or within lists.
A candidate needs comparison of the debtor and act. Multiple results require
manual review. An empty response, redirect, partial update, changed filter
or inconsistent count cannot establish absence. A lookup grants no creation
authority. Offline Chromium covers these boundaries in `tests/test_assignment_print.py`.
Paired searches in a separate read-only process reproduced both an existing
case and an empty result on the live registry. The initial list can exceed
12 seconds. Wait for the controls after each full navigation. Reuse only
fresh, explicitly public scripts and styles within the same paired search.
The assignment form uses a separate cache with those same restrictions
for selector postbacks, discarded on failure or before Save. Never cache
list pages, card responses, autocomplete results or exports. A timeout means the
search is inconclusive. No postback may be replayed automatically.

**Сверить сохранение** can offer the court and document choices before
submission. Only a subsequent explicit Save may use the signed choice.
When a document or protocol differs, **Сверить карточку в СРО** links to
the existing appointment only after matching the saved court and debtor
IDs, docket and act date. This temporary link grants no receipt, automatic
collection or write. A pending selection requires a fresh comparison.

**Открыть реестр назначений** opens the list for manual verification, including
legacy ready entries whose saved bindings cannot support the automatic check.
**Проверка дела и копирование реквизитов** groups saved office fields for explicit copying.
The debtor comes from the linked card, the applicant from the assignment and
the practitioner number from the matching catalogue reference. Refusals omit
practitioner and hearing information. Unsaved edits hide the prepared controls.
### Binding and submitting an assignment

**Сохранить назначение в СРО** resolves the native selector IDs on a
completed, saved assignment. Verify the debtor against the card name and
INN and the manager against their person card and registry number.
For a linked company, verify its saved registry GUID, INN, names and OGRN
against the live card. A missing registry OGRN may be supplied later if it
matches the reviewed one. Accept the reviewed name and validated full and
short registry names for both document annotations. Never infer an acronym
from initials or ignore a conflicting INN or docket.
Read the registration number, registration date, document date and separate
directional number from each linked card. A native label can end with sender
text or show empty В/И fields. An exact registration hit permits opening
the card. A single result with both directions empty and no partial registration
match may be inspected, but must then have the exact requested directional
number on the card. Compare registration dates as calendar dates. Treat
the empty date mask as absent only for the optional document date.
A genuinely empty directional number requires an exact registration and an explicit choice.
For a new outgoing link, prefer the exact docket and a matching explicitly
labelled act date in the annotation. Never substitute a document date or
registration date. Otherwise require a matching debtor identity. A name
or INN alone requires confirmation. Empty annotations, bare dockets and
contradictory evidence cannot authorize a new link. Sign the complete list
when an employee must choose. An existing saved selector is checked against
the full set of non-conflicting results, even if a stronger option appears.
Never overwrite a contradictory reference with the registration number. **№ исходящий**
is distinct from the registration number. A matching debtor and INN or
docket can share one line. Normalize spacing and compare the entire remaining
name across line breaks after removing case, INN and explicitly labelled act
dates. A second party or conflicting date stops the operation. Compare native
selector GUIDs independently of hex case. Require one value per selector
through selection, Save, readback and printing.
Incoming documents still require positive ownership evidence. The incoming
order journal also uses a structured hearing or petition description with
a region, a two-digit case year, a surname with initials and an empty AU
slot. Offer this for explicit staff review only when the entire template
matches the one 20xx docket and both initials of the verified person.
Do not expand short years in free text, match companies by initials, or
automatically select even one such document for a new assignment. Recheck
its signed choice and the saved selector GUID. See `tests.test_assignment_binding`
and `tests.test_assignment_editor_template`.

An exact court label can identify multiple distinct records. Before Add,
show links to the native cards. For two or three options, include the
first available contact address in the signed choice. Also ask to confirm
an incomplete outgoing annotation. The employee must select a court when
ambiguous and explicitly confirm an incomplete outgoing document. The
ten-minute proof binds the staff member, session, draft, ordered choices,
other selector identities and all offered document GUIDs, dates, registrations and annotations. Recheck the live
options on submission. Match identical labels against the fresh autocomplete
response and check the actual hidden ID before releasing each postback.

For a new assignment, allocate one technical blank, record its URL, fill
and verify all native fields, then issue one guarded Save in the same
request. The Office form is the review surface. No screenshot is needed.
A transient search failure allows one new browser before Add if neither
the current nor archived list has shown a candidate. After
allocation, an interrupted fill can resume once on the committed blank
only after checking the employee session, draft, chosen records and
ownership again. A lost Add with no recorded URL stays held. Automatic
retries have a shared start cutoff. They cannot grant another Add or Save.

After a lost Save response, use the original committed claim and read the
exact allocated URL through the registry. A transient read failure or a
matching selection whose record is not visible yet permits one more read.
A different record, changed fields or missing proof cannot trigger document
collection. See `tests.test_assignment_binding` and
`tests.test_assignment_effects_postgres`.

A pre-Save retry can reuse a known blank only after revalidation. A fresh
browser verifies the registry result, card URL, fields and chosen identities.
The saved court ID resolves duplicate labels on readback. The confirmation
scope binds all submitted selector IDs. Queue document collection only
after successful verification. Numbered printing requires a confirmed Save.
A matching existing assignment is reported separately and never edited.
SROArbitr may leave a blank record even if Save failed. A committed
`assignment_sro_effect` claim prevents repeating Add by assignment, docket
or outgoing record. A verified existing match reserves the same keys.
The primary row retains the actual document GUIDs. Display receipts bind them
to the current assignment and debtor revisions. Starting a new verification
suspends the display receipt until exact readback succeeds. An unknown result
cannot issue a second Add or Save. The same table reserves overlapping print numbers.
The disposable PostgreSQL restore drill exercises competing outgoing claims
and receipt recovery in both modes using an offline registry. See
`tests.test_assignment_effects_postgres`.
When replacing the Office database, retain old global eligibility number
key digests in the web service's space-separated `SRO_ARCHIVED_PRINT_KEYS`
setting. Include unresolved numbers. Never import the old assignment
records into a clean office or reuse their sequence positions.
When the browser loses the response to an assignment Save, it checks
the local progress endpoint up to three times for a verified receipt
bound to the employee, assignment and current draft and card versions.
This path cannot submit, print or contact SROArbitr. A pending receipt
keeps Save hidden. See `tests.test_assignment_documents` and
`tests.test_assignment_editor_template`.

Use **Сверить сохранение** after an uncertain assignment Save. A registry
match closes the original claim only if the saved scope, staff member,
allocated GUID and verified fields and bindings match. An unconfirmed
result keeps the original claim. Do not reset receipts to retry.

Remote read-only checks covered the empty search, court, debtor, manager,
outgoing field mapping and registration dialog. An archived card led to
a registration with a distinct outgoing field and a debtor-only annotation.
The document list can omit that outgoing value. The appointment and document
cards both exposed Delete.

The isolated Office route exercised 50 unpublished archived refusals against
the live registry across successive development revisions. The pilot used
a temporary 60 s read timeout. The final 15 ran on `538d9532`. Independent
registry reads verified the allocated IDs, fields and bindings for 39 cases
using two individuals and 11 using one organization across 11 courts.
Five outgoing references used the short name on the registered company card.
When readback timed out after Save, checking the original claim recovered
the same ID. Never submit a second Save to recover missing files.

All 50 paired archives reproduced the two original Word documents and
their PDFs byte for byte. Both archive filters and document lookups were
empty after dependent-first cleanup of 50 assignments, 50 outgoing and
19 incoming documents. A separate manual pilot was also removed. Keep
the private operation ledger outside Git. This evidence covers neither
the deployed UI nor live candidacy, eligibility numbering, publication,
delivery or manager notifications.

An all-period registry read shares 90 s across the initial GET and both
archive searches. Allow up to 60 s per navigation or ordinary
script or stylesheet within that budget. Reject late results before Add.
A timeout never retries a POST. Both manual file retrieval
clients allow 300 s for search, verification, download and conversion.
See `tests.test_assignment_print`. A live numbered request returned an
export redirect but failed URL validation. The original claims remain held.
After read-only reconciliation, an explicitly authorized server-side reprint
with its own durable claims returned a DOCX. The stored original matched the
response byte for byte and the PDF preview opened in Office. This did not
exercise the deployed HTTP print route end to end. A prefilled number can
remain unchanged after delivery. It is not proof of issuance or availability.
Wait for the delayed guarded postback and accept browser encoding of the
same export URL only. See
`tests/test_assignment_binding.py`, `sro_robot/platform/assignment_binding.py`
and `sro_robot/platform/eligibility_print.py`.

Implementation lives in `app/api/routes_assignments.py`,
`app/services/assignments.py`, `app/api/routes_assignment_documents.py`,
`app/services/assignment_documents.py` and `sro_robot/core/appointment_extract.py`.
