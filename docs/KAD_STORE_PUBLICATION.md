# KAD helper store publication

## State

Source candidate `0.3.16` keeps the same manifest permissions and origins.
Chromium uses the existing debugger to observe a browser download event for
the selected act when a binary response becomes a download. It does not
request download-manager access or open files on disk. Qualify and publish
the package separately from Office. Source version does not establish store
approval or the version installed on staff devices.

Production links to the unlisted [Chrome Web Store listing](https://chromewebstore.google.com/detail/gidpbdligakmphhjmnkndmhnemlppdhg),
with version `0.3.15` observed on the public listing on 2026-12-24.
The URL is configured in the web-only systemd
drop-in `sro-robot-web.service.d/90-kad-helper-store.conf`. Carry that setting to
replacement hosts and verify **Установить помощник КАД** on the authenticated
KAD search page after activation. Store publication, production configuration and a Windows
pilot are separate outcomes.

The verified Chrome 0.3.15 package from Office tag `sro-v1.8.15` has SHA-256
`81cf1e024d4a2407279cb3b5af867e52c43eb15d7581fca5930d13afa8fa5599`.
The manifest differs from 0.3.14 only in version. On 2026-12-21 the
publisher dashboard confirmed **Ожидает рассмотрения** for 0.3.15 with
automatic publication on approval. Only the ZIP was replaced. All 179
description characters matched before and after submission. Verify approval
and the installed version separately.

The 0.3.14 source includes 0.3.13 direct card navigation, employee-scoped
Office PDF reuse, selective chronology expansion and shared PDF pacing.
No new host permission is required. The filters cover the owned
top-level card request by number and the earlier SearchInstances request.
The worker matches the top frame, tab, URL and request before admitting
recovery. It uses response status and Retry-After, without reading search
bodies. Extension-local storage retains only backoff timing and a repeated
denial flag for this feature. A single retry validates the original employee
and docket using the Office list validator. See `docs/KAD_HELPER_ADMIN.md`.

The Chrome and Edge packages are built from `store_archive("chrome")` and
`store_archive("edge")` in `app/kad_helper_package.py`. Each pins the service to
`https://sro-office.ru` and the source to `https://kad.arbitr.ru`; the builder
excludes the developer README and local/loopback origins. Do not distribute a
developer ZIP or unpacked build. Firefox remains a separate development target
and requires its own manifest, disclosure and qualification before store
submission.

From the repository root, a publisher can create the review ZIP in a temporary
directory after the candidate has been reviewed:

```sh
python3 -c 'from pathlib import Path; from app.kad_helper_package import store_archive; Path("/tmp/sro-kad-helper-chrome.zip").write_bytes(store_archive("chrome"))'
python3 -c 'from pathlib import Path; from app.kad_helper_package import store_archive; Path("/tmp/sro-kad-helper-edge.zip").write_bytes(store_archive("edge"))'
```

Upload only the corresponding package to the matching publisher portal. These
commands package source; they do not publish, sign off, or authorize deployment.
Do not add private profiles, credentials, office documents, or local test data.

## Product and data disclosures

Store listing text must describe the actual workflow. The helper opens
a temporary background KAD tab in the office window and shows visible titles
and dates. On an opted-in undated search, a single visible PDF can be sent
for staff inspection. Multiple documents, manual selection, reprocessing and
dated searches require an employee choice. Visible history may be incomplete.
Neither a title nor a date alone establishes the right act. Employee review
follows extraction. The office server sends text or the full PDF for OCR
to DeepSeek and uses local recognition only during outages.

The extension does not access browser cookies or passwords or read storage
belonging to KAD. Before transfer, the office tab may keep the normalized
single search, request UUID and resume flags in session storage. To validate
a batch, the employee submits the full list and account marker to the office
service before KAD lookup. The office site's local storage retains an
employee-bound encrypted plan, deferred request IDs and a pending transfer
marker with a digest until cleared. No PDF bytes are stored there.
To bind the selected document to the browser response, each browser variant
observes request URL and method plus response status and MIME metadata for the
owned selected-document response chain. The chain can include bounded transient
HTML used for handoff and challenge checks. The office service receives the accepted PDF and candidate/source
provenance. Transient HTML stays in the browser. The helper does not read or replay credential headers, cookies, or
request bodies, and does not use a native host, localhost service, cloud OCR, or
cloud AI in the store package. The PDF goes to the authenticated office HTTPS
service using the employee's current sign-in. Chrome and Edge show their
unavoidable browser debugging notice while the response chain is inspected;
cancelling it stops the transfer. The extension does not save or submit a record
to SROArbitr.

| Store package | Declared permissions | Host access |
| --- | --- | --- |
| Chrome / Edge | `storage`, `debugger`, `webRequest` | `https://kad.arbitr.ru/*`, `https://sro-office.ru/*` |
| Firefox | `storage`; optional `webRequest`, `webRequestBlocking`, `webRequestFilterResponse` | `https://kad.arbitr.ru/*`, `https://sro-office.ru/*` |

There is no `cookies`, `tabs`, or `nativeMessaging` permission. Chrome 121+ does
not grant `debugger` as an optional permission, so Chrome/Edge declare it at
installation. Firefox's optional response-filter permission is not needed for
the Chrome/Edge package. Store declarations must match the uploaded package
variant and the publisher's current questionnaire.

The publisher must keep the listing, privacy notice and permission declarations
consistent with the exact package and production behavior. The privacy notice
must accurately explain collection, use, storage and sharing of case identifiers,
selected PDFs and task provenance. Do not claim that data never leaves the
browser: the selected PDF is sent to the office service.

## Store assets and rollout

- Extension icons: `browser-extension/kad-helper/icons/icon-16.png`, `icon-32.png`, `icon-48.png`, and `icon-128.png`.
- Chrome small promotional tile: `browser-extension/kad-helper/store-assets/chrome-small-promo-440x280.png`.
- Reproducible AppKit renderer: `browser-extension/kad-helper/store-assets/generate_assets.swift` (run with `swift browser-extension/kad-helper/store-assets/generate_assets.swift browser-extension/kad-helper/store-assets`).
- Store screenshots are maintained at `browser-extension/kad-helper/store-assets/chrome-candidate-selection-1280x800.png` and `chrome-helper-connection-1280x800.png`. They are listing assets, separate from the extension ZIP.
- Verify store listing, privacy URL, support contact, package hash, managed installation and a bounded synthetic Windows Chrome/Edge pilot against current publisher and release records before widening distribution.
- Never provide reviewers staff accounts, SROArbitr credentials, real case identifiers or real documents. Use a purpose-built synthetic reviewer account when access is needed.

To configure official listing links, use approved HTTPS URLs:

```text
APP_DEBUG=0
APP_PUBLIC_ORIGIN=https://sro-office.ru
KAD_HELPER_CHROME_STORE_URL=https://chromewebstore.google.com/detail/gidpbdligakmphhjmnkndmhnemlppdhg
KAD_HELPER_EDGE_STORE_URL=<approved Microsoft Edge Add-ons listing URL>
KAD_HELPER_FIREFOX_STORE_URL=<leave unset until separate Firefox AMO qualification>
```

Only approved official HTTPS listing URLs pass configuration validation. This
configuration controls links on the authenticated KAD search page; it does not
publish a package. Production changes still follow the release workflow. Do not
configure a Firefox listing before separate qualification.

## Official publisher references

- [Register a Chrome Web Store developer account](https://developer.chrome.com/docs/webstore/register)
- [Chrome Web Store image requirements](https://developer.chrome.com/docs/webstore/images)
- [Chrome Web Store privacy policy requirements](https://developer.chrome.com/docs/webstore/program-policies/privacy)
- [Register as an Edge extension developer](https://learn.microsoft.com/en-us/microsoft-edge/extensions/publish/create-dev-account)
- [Publish an Edge extension](https://learn.microsoft.com/en-us/microsoft-edge/extensions/publish/publish-extension)
- [Firefox Add-ons distribution](https://extensionworkshop.com/documentation/publish/distribute/)
- [Firefox Manifest V3 add-on ID requirement](https://extensionworkshop.com/documentation/develop/extensions-and-the-add-on-id/)
- [Firefox built-in data collection consent](https://extensionworkshop.com/documentation/develop/firefox-builtin-data-consent/)

Live KAD availability and selector coverage remain distinct from synthetic
browser fixture checks. Never bypass access challenges, infer legal document
type from its title/date, retry an uncertain receipt before reconciling it, or
use the helper to save or submit an SROArbitr record.
