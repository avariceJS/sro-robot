"""Release tentative INNs left by previously rejected manual PDFs.

Revision ID: 20261208_rejected_manual_inn
Revises: 20261105_refresh
"""

from alembic import op


revision = "20261208_rejected_manual_inn"
down_revision = "20261105_refresh"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Use the original rejection actor and the existing revision trigger.
    # A recorded staff edit or assignment is outside this repair's scope.
    op.execute("""
        UPDATE public.debtor_card_draft AS card
        SET inn = NULL,
            version = card.version + 1,
            updated_by_id = rejection.user_id,
            updated_at = clock_timestamp()
        FROM public.task AS task
        CROSS JOIN LATERAL (
            SELECT event.user_id FROM public.event AS event
            WHERE event.task_id = task.id AND event.kind = 'rejected'
            ORDER BY event.id DESC
            LIMIT 1
        ) AS rejection
        WHERE card.source_task_id = task.id
          AND task.status = 'rejected'
          AND task.scenario = 'person_card'
          AND task.recognized -> '_internal_preparation_v1' ->> 'state' = 'prepared'
          AND task.recognized -> '_internal_preparation_v1' ->> 'card_id' = card.id::text
          AND task.recognized -> '_kad_source_v1' IS NULL
          AND rejection.user_id IS NOT NULL
          AND card.entity_kind = 'person'
          AND card.preparation_state = 'prepared'
          AND card.version = 1
          AND card.inn IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM public.assignment_draft AS assignment
              WHERE assignment.source_task_id = task.id OR assignment.debtor_card_id = card.id
          )
    """)


def downgrade() -> None:
    # Keep the new history and released claims. Another card may own the INN.
    pass
