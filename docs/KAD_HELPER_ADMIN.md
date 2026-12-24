# KAD helper administration

Employees can install [СРО Робот — помощник КАД](https://chromewebstore.google.com/detail/gidpbdligakmphhjmnkndmhnemlppdhg)
directly from the Chrome Web Store. Open KAD search in Office and choose
**Установить помощник КАД** if the extension is missing. Return to Office
and reload the page if prompted. For production configuration see
[store publication](KAD_STORE_PUBLICATION.md).

The optional managed Windows rollout below requires a separate pilot.
The Edge Add-ons ID and policy deployment remain unverified.

## Before rollout

1. Confirm the exact candidate version has passed the publisher's review
   and that the listing displays the approved Russian copy and privacy policy.
2. Record the store-assigned extension ID, official listing URL, package hash,
   reviewed version, and approval date in the change record. Chrome and Edge have
   distinct IDs and listings even when built from this repository.
3. Complete a bounded Windows pilot in the managed browser and office network.
   Verify extension installation/update, the browser notice, an explicitly chosen
   synthetic or owner-approved KAD PDF, receipt reconciliation, and local task
   provenance. Live KAD availability and selectors are not qualified by offline
   tests. The visible inventory can be incomplete and still permit an explicit
   employee choice. Stop on a missing or changed candidate, access challenge,
   acquisition failure, or unknown receipt; reconcile uncertain receipts first.
4. Confirm the HTTPS office origin, authenticated access, local OCR/parser, and
   published listing URL configuration. Never enable a developer ZIP as staff
   distribution.
5. Define the rollout organizational unit/group and rollback owner. Force-installed
   extensions are managed centrally and users cannot remove them; use a small
   pilot scope before expanding.

## Chrome Enterprise

In Google Admin Console, use **Devices → Chrome → Apps & extensions** (or the
managed Chrome browser Apps & extensions page), select the pilot users or enrolled
browsers, and add the approved Chrome Web Store item with **Force install**. Record
the store ID assigned after approval. Do not substitute an unofficial CRX or a
developer package. Google documents Chrome Web Store force installation and
organization scoping in [Automatically install apps and extensions](https://support.google.com/chrome/a/answer/6306504).

For a Group Policy/registry based Windows deployment, distribute the current
Google Chrome policy template from the organization's approved admin channel and
configure `ExtensionInstallForcelist` under the managed Chrome policy. One list
entry is:

```text
gidpbdligakmphhjmnkndmhnemlppdhg;https://clients2.google.com/service/update2/crx
```

Verify that the managed client
reports the intended item and update source in `chrome://policy` and the extension
page. Chrome periodically checks the store for updates; an active extension may
finish the update after it becomes idle or the browser restarts.

## Microsoft Edge for Business

In the organization's Edge management channel, add the approved Microsoft Edge
Add-ons listing to the pilot policy. For Windows policy deployment, use the
Microsoft Edge policy template and `ExtensionInstallForcelist` with this entry:

```text
<APPROVED_EDGE_EXTENSION_ID>;https://edge.microsoft.com/extensionwebstorebase/v1/crx
```

The policy accepts a store ID and optional update URL; for a store listing, prefer
the Edge Add-ons service. The precise update endpoint must be checked against the
approved item's current publisher record before use. Do not copy the Chrome ID or
Chrome update URL into Edge policy. Verify installation and policy readback at
`edge://policy` and `edge://extensions`. Microsoft's [ExtensionInstallForcelist
policy reference](https://learn.microsoft.com/en-us/deployedge/microsoft-edge-policies/extensioninstallforcelist)
documents supported update URL behavior and managed installation.

## User-facing behavior and support

An office search creates an inactive KAD tab in the same browser window.
The office keeps focus and displays the act choices. The helper closes its tab
when the run ends or staff cancel it. A stopped search offers a separate manual
KAD link. An uncertain transfer stays available for receipt reconciliation.

The browser displays its own debugger-access notice when Chrome or Edge reads a
PDF response. This notice is expected by the current design; cancelling it stops
the transfer. Do not instruct staff to bypass browser warnings, access challenges,
or KAD rate limits. The visible candidate inventory may be incomplete. Stop
and escalate when a candidate is missing or changes, or when an access challenge,
acquisition failure, or unknown receipt prevents a safe handoff.

Starting with 0.3.5 an employee-bound, ordinary office search without a date
can inspect one visible PDF automatically. The application opts in explicitly.
The office retains the incomplete chronology, exact URL, hash and inspection
reason. A single visible PDF is not evidence that the act is the correct one.
The worker checks the docket, first-page order caption, printed date, any
listed date and debtor role before staging internal person and appointment
drafts. Staff confirm the values. Multiple visible PDFs, dated searches
and standalone mode retain explicit choice. Use **Выбрать другой акт** from
a pending review to open the chronology again. The standard Office search
does not offer manual mode or force another recognition run. Title ordering
and local filtering never select a PDF.
Update the office application and OCR workers before activating the helper.

For an older requested date, the helper can follow up to three consecutive
visible pages in one verified chronology section. It waits for the page's
rows to load and rechecks the active page and its PDF list before acquisition.
Only candidates on the verified current page are offered.

When no visible document matches the requested act date, the office can offer
an explicit repeat search to check the printed date. Staff choose one PDF
from the same case. The worker verifies the docket and date in the current
act's first-page caption. The selected chronology date and requested
act date remain separate in the task. A successful check opens local review;
staff confirmation is required to create any cards or assignments.
After a rejected import, staff can view the stored PDF and return to search
with the failed task's original docket and requested date. The fields remain
editable. Opening the form leaves the receipt and task history untouched and
requires an explicit search before any new request.
If the saved PDF did not establish the docket and date in its caption, staff
can retry the original requested date locally. The explicit action creates a
linked review using the same verified file, and a repeated submission opens
that review. The previous failure remains in the intake history.
If a search stops before PDF transfer, open **Общая загрузка** from the
sidebar. An accepted single PDF links directly to its review. When leaving a
valid single docket in the same tab, the upload page offers the docket and
date for comparison. **Сбросить** drops this context. If transfer may already
have started, reconcile the KAD receipt before uploading that file.

A failed capture of a selected act offers its original KAD link, the case
card, and **Загрузить скачанный PDF** next to the failure. In a list these
actions belong to the failed row. The upload action leads to **Общая загрузка**
and retains the employee's
docket and requested date for comparison in review. It does not create an
automatic KAD receipt. Access barriers stop the list, and uncertain imports
must be reconciled before the helper offers a manual repeat.

### Selected PDF downloads (0.3.16 source)

An unexpected response type can be a binary download, a viewer or an error
page. A screenshot alone does not identify the response. For a selected
HTTP 200 document, `application/octet-stream` and `application/x-pdf` require
a PDF version header, a final cross-reference offset pointing to a table or
stream object, and an end marker. In Chromium a cancelled navigation needs
an additional matching browser download event and complete response bytes
captured for that exact tab, frame, request, method and URL. The helper never
initiates a second download or reads the downloads folder. If acquisition
stops before transfer, check the browser's downloads for the selected PDF
before downloading it manually. A browser download is never an Office receipt.

### Interrupted list searches (0.3.15 source)

A missed status response permits one read of the same request in the same lane.
A missing start reply can resume an exact non-importing binding. A lost
selection reply requires an active acquisition of that same request and URL.
None of these checks replays a command. Unknown POST outcomes still require
receipt reconciliation. Only held choices or explicit deferrals enter the held
list. A failed row waits for the next staff action, even when other rows finish.
Continue cannot release held rows if a late receipt arrives during refresh.

Office also translates the older generic interruption message and labels the
existing helper action when one search remains. It never writes the helper's
plan or clicks Retry on the employee's behalf. Test with
`scripts/dev/kad_pipeline_browser_e2e.py` and the KAD service Node tests.

### Reuse and selective loading (0.3.14)

An Office form advertising `data-kad-reuse` checks the current employee's
receipts before a new single or list search. Offer up to ten recent PDF
versions with the same docket and requested date (including no date).
Show the task, title and available date. The employee can choose a fresh
search because KAD may replace bytes at the same URL. Manual selection and
printed-date checks use the fresh path.

On reuse, verify the stored PDF and its digest, check the selected version
under the source lock and bind the request receipt to the existing task.
Reusing a receipt needs no KAD or recognition request. The protocol still
supports linked reprocessing for existing clients and recovery flows. An uncertain transfer requires receipt checks.

On a direct card, read expanded instances first. Expand one more if there
is no matching act or a single visible result would trigger automatic
inspection. Require explicit choice on partial lists. **Показать остальные
инстанции** expands the remaining sections in place. Never treat a partial
inventory as complete. Printed-date checks keep the full search path.

### Direct Office navigation (0.3.13)

Single and list requests use the same public `/Card?number=<docket>` URL.
Only the normalized docket goes into the URL. No home page, form POST or
second navigation to a UUID is needed. The page can still load its own
resources and chronology. Never promise a fixed total request count.

Require the expected title and a matching heading or chronology number.
Resolve one case UUID from the print or calendar controls independently
of the PDF. Reject conflicting IDs. Preserve the canonical `/Card/<uuid>`
in the Office source, check every PDF against it, and recheck the displayed
inventory at selection. A redirect, access check or unverified card does
not authorize trying a different route.

### Shared search backoff (Chrome and Edge)

Card loads, form searches and selected PDF navigations share a profile gate.
Before a delayed PDF navigation, revalidate the choice in its original tab.
A PDF 429 stops the list, holds new requests for at least 60 seconds or
longer per Retry-After, and never authorizes another PDF as a probe.
The page's own resources and chronology requests are outside this gate. Admission
precedes opening the tab. While waiting, only local extension messages run.
Browsers without confirmed response events keep the longer interval.

Start immediately on an idle profile. A card claim reserves 15 seconds,
shortening to five after a confirmed HTTP 200. A PDF reserves five seconds.
Keep the longer interval for ten minutes after a rate limit. Preparing
another tab and reviewing an existing choice can overlap this wait.

A 429 can arrive on the card GET or an older form POST.
The worker observes the owned request through read-only webRequest events.
It pauses new searches across the profile for at least 60 seconds and honors
longer Retry-After seconds or dates. The Office tab displays the deadline.
Leave it open for one automatic attempt. Staff can cancel or pause. After
reload, explicitly resume the saved list. The first claim after the deadline
reserves a 75-second probe window. A successful response clears the hold.
The list continues serially after checking the employee and receipts.

A second denial of the probe pauses for at least five minutes and requires
manual continuation. A delay over 15 minutes also requires manual resumption.
These defaults are local policy. Never switch profiles to evade a restriction.
Ambiguous denials, access challenges, unknown results and PDF failures do
not authorize automatic Find retries. Never retry an import from this path.
Offline check: `.venv/bin/python scripts/dev/kad_search_limit_browser_e2e.py`.
It tests the packaged direct URL against routed fixtures with a real 61-second
Retry-After and stops at document choice.

### Parallel lists (0.3.11)

Each list holds one employee-scoped Web Lock. Its dispatcher reserves up to
three background tabs, pacing starts at least 1.5 seconds apart. Each tab
has a separate pending request, choice, PDF buffer and transfer fingerprint.
The service serializes receipt reads and merges additional encrypted rows
without changing existing request IDs. After an interrupted transfer check
all outstanding receipts before explicitly resuming. Changing a selected
document on replay is rejected. Successful receipts permit closing only
the matching owned tabs. Retain unconfirmed selected PDFs for recovery.

Only one choice panel is visible at a time. Choices arrive in readiness
order and a later arrival never replaces the current decision. A row error
can be set aside independently. A slow gateway lowers admission to one
for the run. An access challenge or rate limit stops further admissions.
When no date was supplied the helper can pass up to three loaded pages
without PDFs, stopping at the first page with visible candidates. Page
identity and inventory are checked again before the native handoff.

### Dated lists and document choices (0.3.10)

This version advertises dated queue support. A client without that capability
cannot start or restore a dated list. Both transfer and receipt checks must
match the requested date. The 0.3.10 multi-row first pass can defer a visible choice
before PDF acquisition, including a dated choice. It closes the active search
and preserves the unreceipted row. Use **Вернуться к отложенным** to select
acts individually. Access challenges and uncertain deliveries still stop the
list. An undated list can run on earlier queue-capable clients with manual
choice handling. See `tests/test_kad_service_content.mjs`.

### Selected document recovery (0.3.9)

After selection the helper allows a separate five-minute acquisition window.
An Office task link permits cleanup of the matching PDF tab. An acquisition
failure, a lost Office tab or a rejected upload leaves the selected document
available if the browser still has it. If the import response is lost,
the helper checks the receipt and checks once more after 1.5 seconds on
a missing receipt. Check **Сверка** before uploading a copy.
A first definitive size or validation rejection lets staff defer a queue
row. An earlier uncertain transfer keeps its fingerprint.

Multiple matching sections can be visible at once. The helper waits for
rows in each visible paginated section and can follow one unambiguous
pager for a requested date, at most three advances. The visible inventory
is not exhaustive. Do not truncate the source to fit the 100-document or
16 KiB metadata limits. Use manual review if the original inventory cannot
be sent.

### PDF delivery (0.3.8)

The browser can revisit the selected public PDF link after 2 and 6 seconds
for HTTP 500, 502, 503 or 504 with a recognized plain error page. Each
attempt checks the bound office run and top-level KAD document again.
The browser obtains any new intermediate form from KAD. The extension
does not reuse POST data. A second search or document choice is unnecessary.

No retry is admitted for a missing response, access barrier, throttling,
Retry-After header, unverified page, changed tab or invalid PDF. HTTP
failures report the status without response content. No import starts
until the browser delivers a validated PDF. Once import starts, only
the office receipt recovery rules apply.

### Slow KAD pages (0.3.7)

The employee browser opens KAD for both the loopback development app and
the HTTPS office build. Moving the office service to a VPS does not move
KAD access to that host. Distribute the origin-pinned package separately
and refresh open office pages after updating the extension.

The initial navigation shows a local progress page. The older form path
has 45 seconds to prepare its controls. A recognizable incomplete form
can refresh once after a short recheck. A late form continues in place.
Gateway errors still share a two-reload ceiling. Stop on an access check
or throttling. Manual input hands control to the employee.

The older form path reserves one Find before dispatch. The result has a separate
75-second wait within the five-minute office run. After an unconfirmed
result timeout the browser releases the office binding and keeps the KAD
tab open.
No PDF is imported by a late response in a released tab.

### List search (0.3.6)

On the main search page, **Несколько дел или Excel** accepts up to 50 distinct
dockets, one per line or separated by commas, semicolons or tabs. Validation
submits the whole list and employee marker to the office server. It makes no
KAD request. Start the checked list explicitly. Each ordinary search uses
one background tab. Choose an act when prompted. The optional date for a
single search applies only to that search. A challenge or missing
result pauses the list. Resolve access restrictions before continuing.
**Отложить** leaves an unresolved docket for a later explicit pass.

The original browser profile stores the plan under the office origin.
The token is bound to the employee. A Web Lock limits concurrent list execution
within that profile. The 1.5 second delay is local pacing, not a KAD quota.
No list auto-starts on page load. Local storage contains the encrypted plan,
deferred request IDs and, per transfer, a request ID and a digest over
source identity and PDF bytes. Never collect these values in support logs.
The server uses a dedicated employee-scoped key derived from the app secret.
Clearing site data or rotating that secret loses resume access. Accepted
PDFs remain in **Сверка**. The progress count measures PDF receipts. Open
the queue to see recognition, approval and external save status.

The office service resolves the employee's exact receipts on resume and
after each row. Unknown transfers require an explicit check. If the receipt
is still missing, the employee may resume with the same request ID and
identical source and bytes. A closed tab or expired capture can require
reselecting the original PDF. Removing an unfinished list is explicit and
does not retract any import. Check **Сверка** before starting another run.

### Single-search recovery

The extension does not read KAD login cookies, passwords, or KAD page auth storage.
Before transfer, the office tab keeps the pending request UUID, resume flags,
and the normalized docket and requested date for the signed-in employee in
`sessionStorage`. A blank search form can restore those fields on reload.
**Продолжить прежний поиск** resumes the existing lookup after staff act.
Once transfer starts, the tab retains the receipt information and drops the
saved search fields. On reload, **Продолжить приём PDF**
can reopen a confirmed receipt from an empty search form. Receipt recovery
uses the original request key. A pending cancellation has its own check,
and a new search requires the normal docket input.
An active lookup stays with the employee who opened it. After an account
change in the same office tab, the new employee can open a fresh search in
another tab. The office endpoint compares the updated helper's employee
marker with the signed-in user before accepting the PDF.
If the helper is unavailable after transfer started, **Проверить приём PDF**
in the same tab checks the original receipt for the signed-in employee. An
accepted receipt opens that task. An unconfirmed receipt keeps the same key
available for another check. This action reads the office service only.
After the original tab closes, **Сверка** in the sidebar
opens the signed-in employee's accepted acts from the server. Repeated receipts
for the same task appear once, ordered by the last accepted receipt. An act
received again by another employee appears in that employee's history only
after their own receipt has been accepted.
The selected-document response chain can
include transient HTML for handoff and challenge checks, but only an accepted PDF
and its source provenance are sent to the authenticated office HTTPS service.
Task source links, chronology and selection reason are retained for reconciliation.
The helper never calls a model directly or saves SROArbitr records. The
Office worker uses DeepSeek with a local fallback during outages. Match the privacy notice and
store disclosures to the deployed worker before enabling external processing.
Support staff should collect only the extension version, browser version, error
code, request/task reference, and non-sensitive timestamps. Never request a PDF,
OCR text, cookie, password, or real case identifier in external support channels.

## Rollback and updates

For a pilot rollback, remove the extension from the pilot force-install policy and
confirm policy readback. Do not remove evidence of an uncertain PDF receipt or
retry the same acquisition until the office task state has been reconciled.
Normal Chrome Web Store and Edge Add-ons installations receive store-managed
updates. Record each reviewed version and package hash before widening rollout;
do not deploy an unreviewed source build.

## Enterprise references

- [Chrome force installation for managed organizations](https://support.google.com/chrome/a/answer/6306504)
- [Chrome extension update lifecycle](https://developer.chrome.com/docs/extensions/develop/concepts/extensions-update-lifecycle)
- [Edge ExtensionInstallForcelist policy](https://learn.microsoft.com/en-us/deployedge/microsoft-edge-policies/extensioninstallforcelist)
- [Edge extension publication](https://learn.microsoft.com/en-us/microsoft-edge/extensions/publish/publish-extension)
