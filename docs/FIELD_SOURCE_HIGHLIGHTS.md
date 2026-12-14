# Field source highlights

## Current behavior

Review fields can point to OCR word locations when the selected value has an
exact source span and the stored recognition result includes geometry. The
coordinates use one-based pages and fractional positions in the oriented source
page. The pointer locates text; it does not establish identity, debtor role,
correctness, or confidence. Review-only suggestions keep their own source spans.

The review page supports source marks for PDF, JPEG, PNG, and HEIC previews.
PDF locations come from the text layer and from word positions recorded in
the same OCR invocation for scanned pages. Photo locations come from the
OCR pass for the displayed source image. Files previously processed without
coordinates need a new OCR run to show those locations. Unmatched text and
unsupported formats such as TIFF have no inferred source mark.
The original document remains the authority for review.

Marks are open underlines that follow OCR word baselines, grouped by printed
line. In the side-by-side layout only the active field has a visible
connector from its final underline. Inactive lines do not intercept clicks.
In the stacked layout the underlines remain visible. The address-type selector has no separate pointer. Hovering a
connector, field, or label emphasizes the corresponding source and field
label. A different hovered or focused field takes precedence over a prior pin.
Clicking a connector or label pins that emphasis for the current page. A focused connector
also responds to Enter and Space. The **Подсветка полей** switch hides or
restores marks for the current page. Pinning is view-only and never saves a
task or field.

The review strip links to important omissions and flagged values. After
entry of an address without a known type, the selector is offered for
review. Shortcuts focus the field without changing its value or moving
mobile readers away from the editor. The magnifier explicitly brings a
mapped source into view. A later selection supersedes pending navigation,
including a response still decoding. Edited or unavailable sources have no
magnifier. All fields stay in their original order for keyboard traversal.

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
`sro_robot/core/ocr.py`, `app/web/templates/review.html`, and
`app/web/static/field-source.js`.
