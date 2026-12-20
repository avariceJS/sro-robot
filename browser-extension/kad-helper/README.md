# SRO Robot KAD helper

Manifest V3 extension for the employee's ordinary browser. It searches a case in
KAD and transfers a PDF and its original visible chronology to the authenticated
office service for local review. On an opted-in undated search, 0.3.5 can
inspect a single visible PDF automatically. Multiple PDFs, dated searches,
reprocessing and standalone browsing require an explicit choice.

Version 0.3.6 adds employee-scoped list search. Validation sends the list
to the authenticated office service. The browser retains an encrypted plan
and recovery markers in office site storage, with no PDF bytes. Restore in
the same browser profile. Accepted rows are checked against office receipts.

Version 0.3.14 offers explicit reuse of a saved Office task before opening
KAD. A fresh search loads instances on demand and allows full expansion
in the same card. The profile shares admission for card and PDF requests.
A PDF 429 stops acquisition and carries Retry-After into that gate.

Version 0.3.13 opens the public KAD card by docket number for both single
requests and lists. Office does not need a KAD home page or Find submission.
The helper checks the docket in the page and obtains the case ID from print
or calendar links. Only a PDF belonging to this case can enter review.
Do not start a form search after a failed direct navigation. Chrome and
Edge honor the existing shared search pause on a confirmed 429. See
`docs/KAD_HELPER_ADMIN.md`.

Version 0.3.8 can recover the selected PDF after a confirmed temporary
server error. It revisits the same public link at most twice. It does
not replay browser form data or retry an office import.

Version 0.3.11 binds optional act dates to list rows and runs at most three
parallel searches per list. The Office page presents one document choice
at a time while other tabs search or deliver PDFs. Additional numbers can
join the live list. Only exact Office receipts permit PDF tab cleanup.
Access challenges and uncertain transfers stop new admissions.

Version 0.3.9 waits for matching paginated sections to load and gives the
selected PDF its own time window. After an uncertain import it checks the
Office receipt without resending the PDF. A selected document stays open
on failure. A returned task link permits closing only the matching PDF tab.

## Store builds

The release builder is `app/kad_helper_package.py`; it has no dependency on app
settings, environment files, databases, credentials, or browser profiles.

```sh
python3 scripts/dev/package-kad-helper-stores.py --output-dir /tmp/kad-store-candidates
```

The default command builds the Chrome and Edge ZIPs, pinned to
`https://sro-office.ru` and `https://kad.arbitr.ru`. These candidates contain
no loopback permissions or per-request origin rewriting. Chrome and Edge use
the Chromium service worker package and required `debugger` and `webRequest` permissions.
Firefox remains controlled legacy/developer support and is not ready for AMO
submission; `--include-firefox-experimental` builds its separate experimental
archive explicitly. Store links appear to staff only after the official listing
URL is configured in production.

## Controlled development install

The source manifest and authenticated debug-only ZIP retain the localhost
development service. Never distribute the source or unpacked development build
to staff. Production `/kad-helper/download` is disabled; production installs come
from the approved official browser listing.

## Boundaries

- The extension interacts only with the approved office pages and its owned KAD
  tab. It does not extract, copy, or export cookies or credentials; the
  authenticated office page handles admission. It does not use direct search
  APIs or an unattended browser.
- Visible chronology may be incomplete. A document title or date does not
  classify its legal type.
- KAD access checks, challenges, changed candidates, and unknown receipt outcomes
  stop or require reconciliation. The extension never bypasses these controls.
- PDF and source metadata are sent to the authenticated office service. OCR and
  text parsing run on that server; the helper does not save a record to SROArbitr.
- Chrome and Edge display their browser-owned debugger notice while transferring
  the selected PDF. Firefox requires its optional response-reading permission
  and is not a publication-ready store target.

See `docs/KAD_STORE_PUBLICATION.md`, `docs/KAD_HELPER_ADMIN.md`, and the public
`/kad-helper/privacy` page for store review, permission disclosures, managed
deployment, and data handling.

The local development package connects to the configured loopback origin. The
store package uses the office HTTPS origin. A page-owned KAD WebAssembly
failure stops the run and reports the site error before any document import.
