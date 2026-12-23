# Debtor entity cards

## Supported internal kinds

Internal debtor cards are typed as individual (`person`), legal entity
(`legal_entity`), or sole proprietor (`sole_proprietor`). They are distinct
records with type-specific fields and validation. A card is an internal SRO
Robot record; its existence does not establish or change an external SROArbitr
record.

- **Individual:** name components, INN, address and address type, plus
  case, court and source-document context.
- **Legal entity:** full legal name, optional short name and legal form, INN,
  OGRN, KPP, address and address type, plus case/document context.
- **Sole proprietor:** entrepreneur name, INN, OGRNIP, address and address
  type, plus case/document context.

SNILS is excluded from new debtor cards, staff input and SROArbitr form filling.
The source act retains OCR evidence. Conflicting SNILS values can block a
match, but a matching SNILS alone cannot identify a debtor. Existing stored
values are preserved.

The card display-name limit is 512 characters. Longer legal names found by OCR
are truncated with a warning for review; manual saves enforce the card limit.
The parser examines a bounded debtor section (up to 800 characters) and warns
when that boundary is reached. A bounded excerpt or page is shown only when its
source location is known; unknown page boundaries are not inferred.

## Extraction and employee review

Local OCR and the entity parser may suggest a legal-entity or sole-proprietor
card only from an explicit debtor-role section. Applicant, creditor,
representative, and other-party mentions are not debtor evidence. Conflicting
entity kinds, names, identifiers, or multiple possible debtors remain
unresolved for the employee. Suggestions require comparison with the source
document and employee confirmation before they become a reviewed card. OCR
does not verify registry existence, legal status, or identifier ownership.
The review shows the fields for the selected type and keeps cross-type values,
source evidence and warnings visible. Changing or clearing the type exposes
the other fields for correction and keeps the entered values.

INN has entity-specific length and checksum validation. OGRN and OGRNIP validate
their expected length and control digit; KPP is length checked. These are format
checks only. Conflicting values are not silently resolved in favor of one OCR
variant. Short name is suggested only when explicitly labeled.

The current internal model holds one primary address. A type is assigned only
when the source explicitly labels it as registration, postal, or actual. A
generic address remains untyped for employee choice. Multiple address mentions
are not collapsed into one guessed value; the employee must resolve them from
the document. Address components and multiple typed addresses are not modeled.

Corrections become employee-sourced values and lose stale OCR source spans.
Source pointers, where available, locate text only; they do not establish role
or correctness. Unsupported layouts and weak or conflicting evidence stay in
review. Document text and identifiers remain on the local processing path.

## Relationships and appointments

A sole-proprietor card may be linked to a separately reviewed individual card
only after an employee explicitly selects that card. The system does not link by
name or INN automatically and does not merge the records.

An employee can create an internal appointment by selecting a reviewed card at
`/assignments/new`. The employee chooses the card; there is no automatic match
by debtor name or case number. Only eligible case-number and court values may be
prefilled. Other appointment details remain for employee entry and review.
Local confirmation and appointment drafting alone do not submit a card.

## Direct company submission

Employees can explicitly submit a reviewed legal entity from the source review
or its approved internal card in live mode. Sole proprietors stay on their
separate path. Require a reviewed name, legal form and valid company INN.
Check OGRN when supplied. The registry must confirm completed searches before
Add. A unique registry card with the same INN and matching valid OGRN
is an existing match even when the document uses an abbreviation.
If either OGRN is absent, require a matching normalized full or short name
or explicit employee confirmation of both displayed identities. A conflicting
or invalid OGRN, ambiguous result or INN mismatch cannot be overridden.

Prior name conflicts support a read-only lookup from the original task.
A confirmation binds the employee, session, debtor revision and exact registry
identity to one decision. The worker re-reads the same GUID and fields before
linking. Neither lookup nor confirmation can create or edit an external record.
The task retains both names for assignments using the same internal card.
See `tests.test_company_submission_postgres` and `tests.test_assignment_binding`.

Bind the employee, active session, approval and debtor revision before Add,
then bind the returned blank GUID and baseline before filling. Save once and
read back that record without a screenshot step. Keep an uncertain Add or
Save for reconciliation. Only a verified existing match or saved receipt
enables handoff from this submission to an appointment.
See `sro_robot/scenarios/legal_card.py`, `tests.test_legal_card_adapter`
and PostgreSQL `test_direct_company_submission`.

## Qualification boundary

The parser is conservative and review-oriented; performance on office scans,
unusual naming, and unrepresented court layouts is not established by the
parser's syntax checks. It does not verify government registry records or
structurally model address parts. Internal cards do not yet model multiple
addresses, contacts, bank accounts, employees, membership, or registration
history. Live company list and card controls were inspected read-only.
New company Add and Save were tested on synthetic WebForms pages only.
Live external writes and sole-proprietor submission remain unqualified.

Implementation: `sro_robot/core/entity_extract.py`,
`sro_robot/scenarios/entity_review.py`, and `app/services/assignments.py`.
