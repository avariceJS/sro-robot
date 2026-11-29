"""Local review schema, separate from the unchanged 17-field evaluation schema."""
from scripts.dev.quality.court_dataset import FIELDS as EVALUATION_FIELDS

NAME_PARTS = ('last_name', 'first_name', 'middle_name')
FIELDS = EVALUATION_FIELDS + NAME_PARTS

# Only source values that help staff identify and review an appointment act.
# Personal biography and schedule time remain available to local extraction but
# are not part of the expert appointment review surface.
APPOINTMENT_FIELDS = ('case_number', 'doc_date', 'court', 'hearing_date',
                      'debtor_name', 'applicant', 'practitioner')
APPOINTMENT_REQUIRED = ('case_number', 'doc_date', 'hearing_date', 'debtor_name')
HEARING_RESCAN_PROTOCOL = 'appointment-photo-hearing-psm4-v1'
CAPTION_RESCAN_PROTOCOL = 'appointment-photo-caption-v1'
PARTY_RESCAN_PROTOCOL = 'appointment-photo-party-vision-v1'
PAGE_RESCAN_PROTOCOL = 'appointment-photo-page-vision-v2'
MARGIN_RESCAN_PROTOCOL = 'appointment-photo-margin-vision-v1'
FILING_CAPTION_PROTOCOL = 'appointment-photo-filing-caption-vision-v1'
SPREAD_RESCAN_PROTOCOL = 'appointment-photo-spread-vision-v1'
APPOINTMENT_PHOTO_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png'})
PRACTITIONER_APPOINTMENT_REQUIRED = ('case_number', 'doc_date', 'debtor_name', 'practitioner')
