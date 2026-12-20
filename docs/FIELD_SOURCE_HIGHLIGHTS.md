# Field source highlights

## Current behavior

Review fields start with the word locations stored for each selected source span. The
coordinates use one-based pages and fractional positions in the oriented source
page. The pointer locates text. Identity, debtor role, correctness and confidence
remain separate review decisions. Review-only suggestions keep their own source spans.

The review page supports source marks for PDF, JPEG, PNG, HEIC, BMP, WebP and TIFF previews.
PDF locations come from the text layer and from word positions recorded in
the same OCR invocation for scanned pages, including identifier recovery.
Office photo review retains Tesseract TSV or Vision word ranges from the
selected reading. Each crop is mapped into the oriented full photo. Repeated
readings can have identical text and different locations. Never join them by
text equality or by a variant number shared by two supplemental routines.

The preview reports its own normalized spread boundary in `X-Photo-Split`.
The viewer projects words wholly on one side onto that page and skips
gutter crossings. A missing split on a two-page preview suppresses the marks.
The original document remains the authority for review.

On the task review screen, staff can drag across the text printed on the
displayed page and copy the selection with the browser's normal shortcut. The
page image loads first. A private request then obtains embedded PDF text or
runs a bounded local OCR pass on the displayed raster for photos, scans and
PDF pages with a sparse text layer.
This also works on older tasks and on failed tasks whose originals still have
a preview. Selection is tied to the loaded raster, including split photos
and rotation. It does not update the OCR task, its fields or the source file.

For older or repeated quotes, the same page text request can recover marks.
The review snapshot and raster digest must both match. Only the displayed page
is searched, starting with page one. Each field retains its earliest confirmed
occurrence across loaded pages. Names use the complete identity and quoted
inflections, with separate marks for each component. Bound the address and
identifiers to the same person or company and reject conflicting identities.
Look up act details in the first-page caption. A repeated quote can still carry
a review warning even when its location is clear enough to show.

Unknown locations are silent. There is no manual annotation step. An exact
name quote can include a citizenship prefix. On an older task, a self-petition
without a reflexive pronoun needs the matching identifier and a contiguous
bankruptcy clause. Mixed PDFs retain word locations from native pages even
when page one was scanned. These display rules confer no approval or role
evidence. See `tests/test_review_highlights.py`, `tests/test_deepseek_recognition.py`
and the Chromium interaction in `tests/test_review_candidate_template.py`.

Marks are open underlines that follow OCR word baselines, grouped by printed
line. In the side-by-side layout each visible mapped source connects from
its final underline to the field label as soon as the page loads. At widths
up to 960 px the stacked layout keeps the underlines without connectors.
An explicit matching address-type label can have its own pointer. Hovering a
connector, field, or label emphasizes the corresponding source and field
label. A different hovered or focused field takes precedence over a prior pin.
Clicking a connector or label pins that emphasis for the current page. A focused connector
also responds to Enter and Space. The **Подсветка полей** switch hides or
restores marks for the current page. Pinning is view-only and never saves a
task or field.

Important omissions and uncertain values are marked directly on the form.
An ambiguous date keeps the field highlight. Conflicting OCR readings retain
their specific inline warnings. Selecting a field label reveals the mapped
source, including navigation to another page when known. A field with a
single mapped source page outside the current view also has a page button. A later selection
supersedes pending navigation, including a response still decoding.

Zoom, rotation, scrolling, and resizing recalculate positions. Clipped words do
not produce off-screen connectors. Editing a value clears its pointer; restoring
the recognized value restores the pointer when its source still matches. If a
page fails to load, the last decoded page and its highlights stay visible.
**Повторить просмотр** retries the same page in the current document after
a transient failure. For an unsupported preview, staff can download the
original. An initial or newly selected document with no decoded page shows
no highlights.
Successful page changes clear the pin. Names use separate
component spans only when the parser has an unambiguous component boundary.
In fallback person review, a parenthesized former surname stays inside the
original name span. Keep the three current name components separate. A role
immediately before a soft line break still belongs to the name after it.
Old proposals with that explicit role in the saved excerpt are excluded from
prefill. A fresh run is required to recover a missing debtor biography.

## Maintainer contract

- Keep source coordinates tied to the exact recognized variant and text span;
  do not substitute a nearby occurrence or invent page boundaries.
- Keep source pointers separate from confidence, role attribution, approval,
  and operator-entered values. Manual edits must not inherit stale geometry.
- Preserve the image's source orientation and normalized geometry through OCR,
  storage, preview transformation, zoom, and rotation.
- Do not add OCR passes solely for display geometry. Existing recognition paths
  collect text and geometry together where supported.
- Keep pointer interaction accessible, page-local, and non-persistent. The
  switch must control both visible marks and their interactive hit areas.
- When extending formats or OCR paths, verify the source preview, page mapping,
  clipping, field edits, and missing-geometry behavior before documenting
  support.

Implementation lives in `sro_robot/core/source_locations.py`,
`sro_robot/core/ocr.py`, `app/services/review_highlights.py`,
`app/web/templates/review.html`, `app/web/static/document-text.js` and
`app/web/static/field-source.js`.
