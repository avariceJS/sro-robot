# Office recognition and local OCR fallback

The office OCR worker requires DeepSeek Flash. Set `DEEPSEEK_API_KEY_FILE`
to a service-owned mode-0400 or mode-0600 regular file containing only
the API key. The local launcher defaults to `.local-run/deepseek-api-key`.
The fixed destination is `https://api.deepseek.com`. Documents use inline
requests without the Files API. PDFs with usable text send that text. Image
pages in PDFs use DeepSeek OCR, and photographs and TIFF use Flash vision.
Poppler and the existing file size, page and pixel limits remain in use.

DeepSeek supplies Office review values. PDF requests omit layout padding
and empty lines, retain page boundaries and send every page. Source offsets
and geometry use the original text. The response still requires every key.
Absent values may use a single null value member, and only uncertainty needs
an explicit flag. Nonstandard names, dates and identifiers stay visible with
warnings. Docket identity, field sizes, response structure and external
submission checks remain mandatory.

For a KAD determination with a labelled short-year docket followed by two
numeric indices and a quoted Cyrillic letter, require the native first-page
caption, the selected KAD number and the issue date checks. Keep the literal
source span. An unsupported proposal cannot replace a conflicting docket.
A one-page signed closed-hearing notice matching the narrow notice template
stops before cloud processing and asks for the full act. See
`tests.test_deepseek_recognition` and `tests.test_kad_source_identity`.

For KAD person PDFs, local checks of the docket, dates, role, name, INN and
address add review notices. They cannot trigger another paid reading. Only
an explicit model uncertainty flag on a checked field allows one independent
reading within budget. The second request sees no first-pass proposals.
Keep the first values on disagreement or failure. Record issue codes,
second result status and differing field names under `_review_check_v1`.
Agreement cannot clear warnings. See `tests/test_kad_conveyor.py`.

DeepSeek decides which address is the debtor's registration. A registration
proposal with source `deepseek_address` stays editable through internal review
and local save even if the label, party or quote cannot be verified locally.
For a repeated quotation, highlight a literal example within the full label
on the claimed page and retain the warning. A source location is evidence of
text, not proof of ownership. A null address stays empty. An explicit actual,
postal or unclassified address is shown as a note outside the registration
input. Employee changes and clears take precedence. Existing records and
local fallback retain their original semantics.

In employee review, the registration input is authoritative. An explicit
Save to SRO approves the displayed or edited value, including an unchanged
proposal carrying a recognition warning. The worker checks the same employee,
approval digest, address, registration type and bound card. A warning on a
matching case number cannot veto this decision. A conflicting case or
participant remains a separate identity conflict. No model proposal alone
authorizes an external action. See `tests/test_deepseek_recognition.py`,
`tests/test_review_candidate_template.py` and `app/services/person_submission.py`.

The current review screens show the proposed fields and supporting excerpts.
Only matched source text receives offsets. Native PDF spans retain Poppler
geometry. Model-reported photo quotes have no verified boxes. For a dated KAD
selection, a matching case number and date still require existing caption
proof. Missing caption proof, conflicting dates and mismatched case numbers
fail the KAD check without replacing the reading.
Model assertions carry no locally verified debtor-role marker and cannot
automatically prepare a debtor card. Appointment suggestions require agreement
with the existing operative-clause checks.

Only connection failures and temporary HTTP errors (408, 429, 500, 502,
503, 504) allow local recognition. Retry the affected call once when the
remaining budget allows a full attempt and the requested cooldown fits
within five seconds. Missing or unsafe credentials, authentication, payment,
input limits and invalid or empty results fail visibly. Empty individual
fields stay with the cloud reading for review. The stored
`_recognition_engine` is `deepseek-flash` or `local_fallback`. Older tasks
may contain `local`. Private research and expert reviewer tools remain local.

On the Office host, keep the key outside release directories in
`/etc/sro-robot-ocr/deepseek-api-key`. Use a root-owned directory with
service group traversal only and a service-owned private file. The OCR
template drop-in `20-deepseek.conf` sets the path and checks readability
and nonzero size before startup. Preserve this configuration on replacement
hosts. Reconcile the queue before restarting OCR. Verify the running worker
has the path and check a synthetic PDF with local parsing forbidden.
Health endpoints alone do not prove the engine used for a task.

## Interrupted Office delivery

Leased OCR-only workers use RQ maintenance at startup and between jobs.
Each pass looks at up to 50 receipt-backed intake or retry tasks at least
one minute old. A database advisory lock serializes scans. Respect live
leases, active queue entries and outbox backoff. Recovered deliveries
still require a current claim and the existing attempt limit. Retire
obsolete OCR intents separately. Never replay a terminal recognition
failure, SRO command or print request here. Recovery needs a running
worker, PostgreSQL and Redis. This check cannot restart a stopped host.
See `app/services/leases.py`, `tests.test_run_worker` and
`tests.test_kad_source_identity`.

## Local reading and recovery

Useful PDF text keeps the existing fast path. Scanned PDF pages retain bounded
300-DPI raster batches and binary preparation. TIFF frames are decoded sequentially
and preserve empty page positions. Photos retain the existing orientation-aware
loader, preprocessing and bounded HEIC resize. Source TSV comes from the same
Tesseract invocation as text; no second process is needed for word coordinates.

For printed arbitration dockets, recognition removes one numeric index before
the four-digit year (`А40-1234-5/2026` becomes `А40-1234/2026`). The original
span includes the index. Court, serial, year and requested act date still have
to match. KAD search inputs and formal assignment identifiers remain strict.

For a selected KAD act, a two-digit case year printed in the first-page text
layer can match the full docket from the selected case. The printed court
caption must confirm the abbreviated docket and the act date and have no
competing case numbers. The case highlight keeps the literal abbreviated
text. The act year may differ from the case year.

For a decision with one printed date in its first-page text-layer caption,
the labelled docket and current court heading can confirm that date. A date
in the body, a receipt date or a second unmatched caption date requires
ordinary review. The separate announcement and full-text date path still applies.

There is one primary PSM 3 reading per nonblank image/scanned page. At most one
ordinary alternate is requested for an observable defect:

| Observable defect | Alternate |
| --- | --- |
| Photo with a confident oblique text baseline | PSM 3 after rotating a bounded copy |
| Empty or fewer than 32 text characters | PSM 11; photos first check orientation, then PSM 3 if confidently rotated |
| Labelled INN/SNILS could not be extracted | PSM 6; original image detail for INN |
| Apartment/office token without a number | PSM 6 on original image detail |
| Residence/registration label and known identity, but no address | PSM 6 |
| Case heading without an extracted case number | PSM 4 |
| Act heading without an extracted date | PSM 4 |
| Person/debtor label without an extracted name | PSM 11 |

Absence of a field without source evidence does not request another pass. Recovery
uses the same parsers, ownership rules and checksums; no missing digits/apartment
or participant role is invented. Existing specifically gated damaged-INN grayscale/
crop recovery and low-resolution PDF date cross-check remain. These can exceed two
calls for the affected page; they are not mandatory segmentation sweeps. All calls
share the document deadline and existing pixel/page/frame limits.

The oblique-photo detector uses local contrast and row alignment on a small
thumbnail. It searches corrections through 75 degrees in either direction and
rejects weak or ambiguous peaks. Reliable correction consumes the existing
ordinary alternate slot. For sparse photos, a confident right-angle correction
comes first; residual skew can be corrected in the same alternate. The
original-detail identifier or address pass keeps the original raster and
requested segmentation mode. A confident tilt is corrected in the same
bounded alternate. If both readings of a single photo lack a supported case
number, a useful deskewed reading and enough time allow one unrotated
detail read. Only a reading with a supported case is retained from that
extra pass. Its failure or expiration preserves the completed readings.
The original image and primary OCR remain intact.
The corrected raster is not cropped and its area is bounded by the input
raster's area. Its text and spans remain available, while word boxes are omitted
because they have not been mapped back to the original preview. The detector
and rotation are Pillow-only on Mac and Linux; warped, clipped or blurred text
still depends on the quality of the source and downstream evidence.

The date cross-check uses actual OCR of PDF page one as its entry condition,
even when the primary reading needed no ordinary alternate. The embedded-image
PPI gate still applies. A different, consistent date from the lower-resolution
readings is a review suggestion linked to page one and its excerpt. Its field
warning is displayed beside the input. It carries no coordinates from the
superseded reading.

Timeouts in an optional alternate retain a usable primary result. A deadline
that expires before required work completes still fails closed. Failed or
corrupt later TIFF frames never produce a partial document.
Primary and recovery variants keep independent page slots, including blanks; text
from the primary is never copied to manufacture corroborating votes.

Participant identifiers, addresses and review suggestions are scoped to their
own physical page and role. A separate page can contribute a new explicitly
identified occurrence, but an unlabeled continuation on a later page cannot
borrow the preceding name. Court signatory and certificate blocks close the
debtor's field scope. If a checksum-valid identifier repeated under the debtor
also appears in an explicit named practitioner appointment, hold it for manual
attribution and omit it from copyable person suggestions. That source conflict
does not by itself trigger another OCR pass.

For a named petition with a parenthesized biography, field review can use a
valid labeled INN and SNILS from that same block even when the debtor role is
unresolved. If the photo has a single matching case and identity but no usable
address, the worker can reread its upper portion with the outer left margin
removed. Both layouts must agree on case, name, identifiers, address and the
explicit address type. The original readings and role gate remain in force.
The recovered values are review suggestions with a page and source excerpt.

In the office photo workflow, a right-angle correction requires two confident
orientation votes from different resolutions. If the standard views yield one
confident sideways vote and no confident disagreement, a sufficiently large
input can get one bounded, higher-resolution check. The preview uses the same
orientation. A visual gutter between independent text bands enables page
navigation in JPEG, PNG, HEIC, BMP and WebP previews. Single-frame BMP
and WebP render as JPEG. The original remains downloadable.
Whole-frame word rectangles are suppressed on split previews.

On macOS the worker can reread a physical page with local Vision and Tesseract,
using the same capture and appointment rules as the expert reviewer. Other
platforms retain Tesseract and a pixel-based left-page recovery pass. A review
suggestion can include a checksum-valid personal identifier or an address when
two readings agree on the case, the named person and the value. Conflicting
identifiers hold the supplemental identity. When both left-page readings show
filing and identifier labels but leave the person form empty, a higher-resolution
crop of the filing header is read with two OCR passes and subjected to the same
case, participant and field checks. Raw evidence may lack a type. The editable
Office form applies the person address convention above. Two matching corporate bankruptcy captions can
select the organization form and retain the literal legal-form wording even
when the full name is illegible. Reported acts and party requests do not
establish the current debtor. Biographical details from a request to declare a
person bankrupt require a matching filer name and valid personal INN in the
court’s opening description of that person’s own petition.

The assignment form uses a hearing or practitioner appointment from the same
act. A different hearing or cancellation across readings prevents reuse of
the disputed schedule. Localized date recovery requires a unique docket line
and a date above the first body clause, corroborated by two OCR layouts.
A person inferred only from a filing is displayed for staff to assess separately
from the debtor field. Corrections and explicit clears take precedence. No past
review, sample list or file-specific lookup participates in recognition.

Personal form preparation and readback use a checksum-valid 12-digit INN.
An absent or invalid INN leaves that form field empty. The case number remains
in the comment field, including in the close-only browser session.

Fewer readings must not create false unanimous authority. Critical fields from an
OCR-bearing document retain manual-review warnings and partial/candidate role
sources. This blocks automatic internal person-card preparation and keeps the
restricted candidate form-preview path; it is a material automation tradeoff,
not merely a visual warning. A checksum or a single OCR reading is insufficient
to remove that hold. Existing parser ambiguity warnings are never cleared.

Fully searchable PDFs keep their existing policy. A mixed PDF is exempt from the
additional OCR hold only if **every populated Field**, including case/date/court,
is bound to a usable embedded-text page left unchanged by the reader. An unrelated
scanned appendix alone must not disable a text-layer debtor card. Any populated
OCR-sourced/unknown-origin field retains the entire conservative gate, protecting
both auto-draft and explicit form-preview admission. Missing `address_kind` page
provenance currently keeps some typed-address mixed PDFs in review; it is not
inferred from a nearby address. Values, employee suggestions, source spans and
coordinate mapping remain available. Review suggestions never approve a card.

## Lossless scratch transport

The CLI still owns recognition and hard subprocess cancellation. Prepared `L`/`RGB`
images with no explicit encoder options or color-key transparency use lossless BMP
scratch input. BMP is explicitly written with zero DPI: its Pillow default of 96
would change Tesseract's interpretation. Alpha/palette/1-bit images, color-key
transparency (including value 0), and explicit encoder options use the existing path;
eligible PNG fallbacks use compression level zero. Non-PNG formats keep their
encoder. The BMP format override and caller encoder options are restored;
pytesseract still owns temporary cleanup.
No pixels, preparation, OCR passes, models, parser policy or stored originals change.
See [Pillow format options](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html).

BMP `L` has a grayscale palette, unlike PNG `L`; do not assume raw Leptonica Pix
identity. The actual OCR equivalence test below covers text, TSV and coordinates
on installed system libraries, including RGB/ICC and transparency. BMP decoding
also buffers input bytes: memory is a tradeoff, not a claimed improvement.

## Optional host-qualified native CLI (macOS ARM64)

The system 5.5.3 NEON integer matrix kernel uses multiply/widen/reduce operations.
Our small [downstream patch](../scripts/native/tesseract-5.5.3-dotprod.patch) uses
four ARM signed dot-product accumulators with the same packed weights, modular
int32 sums, bias, float conversion and output ordering. It does not change models,
image preparation, segmentation, recovery or extraction. The old branch remains
for compilation without AArch64/DOTPROD. See the [pinned upstream implementation](https://github.com/tesseract-ocr/tesseract/blob/5.5.3/src/arch/intsimdmatrixneon.cpp)
and [Arm's feature specification](https://arm-software.github.io/acle/main/acle.html#dot-product-extension).

This is an **optional host-local executable**, not a portable binary or resident
API. Selection is restricted to native Darwin arm64 with `FEAT_DotProd=1`, exact
qualified binary/model/Leptonica/default-CLI/library/patch hashes and a successful bounded
load/version probe. Only `rus`, `osd` and used text/TSV configurations are hashed;
unrelated installed languages are not read. Genuine custom CLI commands are
preserved. Decoder-link targets are re-resolved; custom DYLD loading is withheld.
A changed/missing qualification falls back before OCR. Started OCR is
never replayed on another executable. After stored-document integrity validation,
RQ opts its per-document budget into selection immediately before the first real
OCR/orientation call. The deadline is checked before and after preflight, which
runs once across primary/recovery calls. Text-layer-only PDFs skip preflight;
direct library callers keep their command unless they explicitly opt in. A cached
older worker budget retains its existing eager selection until source reload.
An owned selection is revalidated on subsequent jobs; no selection changes during
an active parse. Linux and hosts without qualification retain system Tesseract.

```sh
.venv/bin/python scripts/dev/tesseract_native.py build
.venv/bin/python scripts/dev/tesseract_native.py qualify
```

Build requires existing Homebrew Tesseract 5.5.3, Leptonica 1.87.0, model directory
`/opt/homebrew/share/tessdata`, Apple command-line tools and Python 3.13. An explicit
`--tessdata` must match the effective system model directory. Official source and
isolated CMake 3.31.10 wheel are pinned by SHA-256; no service packages, shared
libraries or models are installed/replaced. Compilation pins Clang, removes
inherited build flags, uses two jobs and stops for serious heat, low available
memory, swap growth or a three-minute compilation work bound (health probes and
reaping have bounded extra allowances). Temporary sources/tools
are deleted on exit. A synthetic check compiles the actual old/new kernel against
an independent modular scalar reference, including overflow, output tails and
unaligned buffers. No document content is sent anywhere.

Qualification uses the existing 4 PNG + 21 HEIC with one-thread CPU limits, fresh
processes/private byte-checked copies, actual completed OCR counters and exact
full text/TSV/card/suggestion/source/recovery comparison. It requires a measured
speed benefit, publishes an immutable hash-named executable and atomically
replaces the selector **last**, after final load validation. Failed upgrades keep
any previous selector. A build/qualification lock prevents concurrent operations.
Owned child groups are cleaned on failure, timeout and deferred SIGINT/SIGTERM.
The supervisor reserves the exited leader with `waitid(WNOWAIT)` until group cleanup
and reaping; it never signals after losing custody. Darwin's zombie-only group
permission result is ignored only after verifying no live group member remains.
Any difference stays private for manual review and never qualifies the candidate.
Local runtime/license/manifest live under ignored `.local-run/tesseract-native`;
no model/result cache is used. `SRO_TESSERACT_NATIVE=0` disables selection. Existing
workers must normally reload verified source to use the hook; no worker, database,
production or deployment is started/restarted by either command.

The native line-image transport also keeps the existing PNG round trip but uses
compression zero on a separate deep copy only when the raster is at most 8 MiB
and has no colormap or text metadata. Larger/metadata-bearing images retain the
original encoder. This avoids shared-header mutation and Leptonica's partial
metadata-copy failure case. Copy allocation failure or PNG0 failure retains the
original PNG encoder, followed by the existing PNM fallback. Pixels, resolution,
alpha and coordinates are not scaled/changed. The upstream experimental Pix flag
changes serialization/aliasing contracts and remains disabled.

The builder links a synthetic check against the **actual patched ImageData class**:
94 comparisons cover depths, palette/alpha, DPI/text, shared callers, eligible
branch liveness, the large-buffer fallback, metadata-copy failure avoidance and
forced pixel-copy failure. The 8 MiB bound limits the extra raster copy, not total
process memory; encoded buffers and RSS are qualified separately.

### Optional compiled macOS Vision helper

Run `python3 scripts/dev/build-appointment-vision.py` on the Mac to compile the
existing Vision script. The executable stays in a private local directory and
is selected only for its Swift source digest, architecture and macOS version.
Set `SRO_APPOINTMENT_VISION_NATIVE=1` in the local OCR worker environment to
select it. The default, `SRO_APPOINTMENT_VISION_NATIVE=0`, or an absent or
unqualified executable uses the normal Swift command.
The recognition options, photo transforms and evidence protocol are identical.
The build is optional and is never performed during a document job.
In an alternating four-photo comparison on the Mac, raw Vision responses
matched in both modes. A follow-up across 45 stored photo originals compared
complete parser results and captured text. All 45 pairs matched. The median
parse time was 11.633 seconds with interpreted Swift and 10.773 seconds with
the compiled helper. These timings exclude the one-time build.

## Measured evidence and limits

CPU measurements used an interactive M4 Pro Mac (24 GiB, 12 logical CPUs), existing
4 PNG + 21 HEIC originals, fresh processes/private copies verified by SHA-256,
alternating versions and one-thread limits. Direct `parse_file` calls bypass DB,
Redis, queues and saved results. Every measured call completed real Tesseract OCR.
Times include decode/preparation/OCR/field parsing; core imports and dependency downloads
are outside the interval. Nested OCR time is not added to total a second time.

| Matched comparison, 25 documents | Before | After | Full payload matches |
| --- | ---: | ---: | ---: |
| PNG compression 6 -> 0, against `7dd89f6` | 142.96 s | 133.39 s | 25/25 |
| PNG0 -> eligible BMP, against `1e1e2a4` | 133.21 s | 130.03 s | 25/25 |
| Both scratch changes vs `7dd89f6` | 138.27 s | 125.61 s | 25/25 |
| System CLI -> same-source Release rebuild | 123.93 s | 109.36 s | 25/25 |
| Same rebuild -> SDOT kernel (same three-way run) | 109.36 s | 92.22 s | 25/25 |
| Final guarded native bundle vs transport-optimized system CLI | 127.07 s | 77.52 s | 25/25 |
| All four changes, including selector, vs `7dd89f6` | 139.43 s | 77.62 s | 25/25 |

Transport alone improved its matched run by 9.2%. The combined final path improved
its own paired baseline by **44.3%**. A plain Release rebuild accounts for part of
the native gain; do not attribute all of it to SDOT. All 47 completed OCR calls
per variant are
retained; 43 eligible final inputs use BMP, four retain PNG. Equality includes raw
text, complete TSV, all fields/warnings, employee suggestions, ownership evidence,
source spans/boxes and recovery decisions. No changed values or new omissions were
observed relative to `7dd89f6`. This is **not independent proof of correctness**.
The integrated final path also
matched all 18 document pairs (six documents, three alternating repeats): batch means
12.77 -> 8.68 s (selection overhead included). In that same three-way run the
previous native bundle averaged 8.67 s: internal PNG savings concentrate on the
other heavy photos, not this original six-file subset. A separate standalone native
comparison against the transport-optimized system CLI was 11.81 -> 8.40 s; it
excluded host-selection overhead and used a different load interval.
Three-repeat six-document stage checks also matched all 18 pairs each: mean batch
12.76 -> 12.42 s for PNG0; then 12.42 -> 12.24 s for BMP. Host load varies, which is
why each accepted step has its own paired baseline. These are not VPS measurements.
The subsequent lazy-preflight change matched all 12 document pairs (six documents,
two repeats), including actual command hash, 20 completed OCR calls per variant and one
preflight per document. Batch means 8.75 -> 8.68 s do not establish a further image
speed gain. A synthetic text-layer PDF check verifies zero preflight/OCR calls;
no full-PDF timing benefit is claimed.

Memory admission checked system available percentage, swap growth and thermal/power
warnings; OCR stayed sequential. Availability was 40-50%, pre-existing swap declined,
and native thermal state was nominal. A separate 50-ms PID-tree RSS probe on the
largest baseline upper-bound case measured PNG0 511.0 -> BMP 529.1 MiB (+18.1 MiB).
The pre-line-codec native bundle
measured 540.8 -> 532.4 MiB against `7dd89f6` on that control.
Final line-codec controls measured sampled RSS 476.2 -> 527.5 MiB and
535.1 -> 535.2 MiB; short preparation peaks can fall between samples. Separate
parent/maximum-child peak sums were 535.0 -> 543.5 MiB on the first control. In the
final paired 25-file run the largest such upper bounds were 548.8 -> 534.8 MiB.
These sums need not occur simultaneously. Sampled RSS is not an exact peak/PSS. Page/pixel,
worker-count and concurrency safeguards are unchanged. Deployment-library behavior
needs separate release verification; Linux CI uses synthetic inputs, never samples.

The earlier five-pass six-document observation was 44.57 -> 12.46 s. Its three
changed values (two courts, one uncertain organization name), five additions and
removed alternatives still lack independent original-image adjudication. A targeted
four-document audit replay reproduced them in 46.65 s; private audit evidence stays
local for owner review. Faster transport leaves those results and raster auto-card
holds unchanged. Never label a filled field or high confidence as correctness.

The final native CLI phase consumed 67.46 of 77.62 s, including process/model
startup and recognition. This is not a pure kernel-only timer. Preparation/read
took about 6.59 s; parser work remained under 1%. Further work must address
measured native recognition cost without discarding useful recovery data.
A P5/PGM transport probe was rejected: native decoding was slower despite cheap
encoding. Previous resident `tesserocr`/PIL-SetImage results were not reliably faster
or equivalent; the current RQ worker forks jobs, and CLI cancellation stays intact.
Rejected rules for unclosed organization names must not be reinstated without new
evidence: they produced role conflicts and lost fields in the earlier comparison.

Further compile probes were rejected on four heavy documents, two alternating
repeats, with all eight payload pairs identical: forced ThinLTO 42.68 -> 42.09 s
(1.4%, insufficient to justify overriding upstream's ARM restriction), M4 scheduling
42.74 -> 43.46 s (1.7% slower). Their binaries, sources and tools were removed.

## Bounded batch observation

The existing worker entrypoint supports 1-4 processes and refuses parallel OCR
without durable OCR leases. No worker count, lease setting, queue or real database
was changed. A separate **different six-document heavy batch** on the same Mac
used fresh Python/Tesseract processes with one-thread limits and warm OS caches:

| Processes | Batch median (range), three repeats | Max sampled tree RSS |
| --- | ---: | ---: |
| 1 | 24.94 s (24.38-25.16) | 538 MiB |
| 2 | 15.11 s (14.83-15.12) | 1016 MiB |
| 4 | 8.65 s (8.61-8.67) | 1741 MiB |

All 54 document results matched verified single-process full-payload hashes, with
108 completed real OCR calls. Order was 1/2/4, 4/2/1, 1/2/4. Wall time includes
launches, parsing/preparation, result writing and observer overhead; byte-checked
input copying is outside it. RSS was sampled every 100 ms, includes shared-page
double counting and excludes the observer/RQ parent. Available memory stayed at
least 42%, thermal state nominal, swap did not grow. This is makespan for this
short uneven batch, not a sustained-queue optimum, actual RQ RAM or VPS evidence.
Operational parallelism still needs the existing lease/resource admission; this
measurement does not enable it automatically.

## Focused verification

### PDF source-location alignment (2026-11-20)

The Poppler geometry reader converts shared word coordinates once while retaining
physical line grouping, token ordering and exact span alignment. Five paired
passes over cached layout text and bbox XML from 149 private PDFs reduced median
alignment time from 1.241 to 0.970 seconds (21.9%). This isolated timer excludes
Poppler and includes the same result check on both sides.

Three paired complete `parse_file` runs on the same 149 originals took
10.857/10.950, 11.591/11.256 and 11.560/11.433 seconds. The median decreased from
11.560 to 11.256 seconds (2.6%), with all 447 paired cards identical. Independent
checks also matched all word spans and boxes on 400 generated layouts. The change
has no measured effect on photo recognition speed.

### Parser hot-path qualification (2026-11-17)

An unanchored three-word debtor-name expression was scanned twice even when its
required `(должник)` / `(далее — должник)` suffix was absent. A necessary-suffix
guard skips only impossible matches; suffix-present inputs retain the existing
expression, Match objects and source offsets. The optimization has no name or
document-position cutoff and keeps no document-text cache.

Three alternating fresh-process comparisons processed the same 149 private PDF
originals locally, with byte checks, one-thread limits, separate private scratch
directories and actual `parse_file` calls. The legacy control bypassed only this
guard; both sides used the same unit-number fix and runtime. Total processing
medians were **11.878 -> 10.831 seconds (8.8%)**. Individual pairs were
11.650/10.847, 11.878/10.618 and 12.001/10.831 seconds. Processing includes PDF
reading, preparation, OCR and extraction; interpreter/import startup and input
hash checks are outside this timer. All **447 paired complete payloads** matched,
including text/TSV, fields, warnings, source geometry and recovery choices. Each
149-document run completed two OCR calls; most documents used embedded PDF text.
This is Mac PDF-processing evidence, not an image-OCR or VPS speed measurement.

Fresh before/after recognition of all 26 existing photos completed 49 OCR calls
each and matched every reading and complete field payload. Totals were
79.999/81.342 seconds; that single pair establishes no photo speed gain. Synthetic
address checks establish literal-unit handling; real spelling/field accuracy still
needs human references. All measured originals were already development-exposed.
Private measurements are retained outside Git under the owner's OCR evaluation
storage; no document text, values or identifiers enter CI.

Checks use synthetic data and mocked OCR, except `test_ocr_transport`, which runs
four tiny real text/TSV comparisons when system Tesseract/rus and a Cyrillic font
are available. CI is configured to run it with its installed Tesseract/Leptonica.
Generated text checks liveness, not perfect spelling across fonts/model versions;
exact PNG/BMP output equality remains the contract. These checks never OCR the
private corpus or access production services. The optional native integration check
also verifies real synthetic text/TSV and rotated OSD against system Tesseract when
a qualified local runtime is present; otherwise it skips:

```sh
APP_DEBUG=1 \
APP_SECRET_KEY=synthetic-verification-session-key-0000000000000000 \
DATABASE_URL=postgresql+psycopg://synthetic:synthetic@127.0.0.1:1/sro \
MIGRATION_DATABASE_URL=postgresql+psycopg://synthetic:synthetic@127.0.0.1:1/sro \
REDIS_URL=redis://synthetic:synthetic@127.0.0.1:1/0 \
.venv/bin/python -m unittest \
  tests.test_ocr tests.test_ocr_recovery tests.test_ocr_transport tests.test_heic_ingestion \
  tests.test_native_tesseract tests.test_tesseract_native_tool \
  tests.test_worker_recognition tests.test_worker_duplicate_guard tests.test_worker_lease_guard \
  tests.test_worker_error_safety \
  tests.test_source_locations tests.test_entity_extraction \
  tests.test_mixed_classification tests.test_person_detection \
  tests.test_person_attributes tests.test_person_detection_review \
  tests.test_applicant_evidence tests.test_review_field_evidence \
  tests.test_bulk_preparation tests.test_mixed_lifecycle
```
