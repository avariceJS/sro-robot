"""Retain native document identities on the primary assignment claim."""

import sqlalchemy as sa
from alembic import op


revision = "20261224_assignment_links"
down_revision = "20261216_kad_failure_closure"
branch_labels = None
depends_on = None


def upgrade():
    for column in ("incoming_guid", "outgoing_guid"):
        op.add_column("assignment_sro_effect", sa.Column(column, sa.String(36)))


def downgrade():
    op.execute("LOCK TABLE assignment_sro_effect IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM assignment_sro_effect
                   WHERE incoming_guid IS NOT NULL OR outgoing_guid IS NOT NULL) THEN
            RAISE EXCEPTION 'Assignment document links require a forward migration';
        END IF;
    END $$""")
    op.drop_column("assignment_sro_effect", "outgoing_guid")
    op.drop_column("assignment_sro_effect", "incoming_guid")
