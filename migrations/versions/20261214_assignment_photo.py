"""Keep the exact SRO assignment blank and its separate Save claim."""

from alembic import op
import sqlalchemy as sa


revision = "20261214_assignment_photo"
down_revision = "20261214_sro_effect"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("assignment_sro_effect", sa.Column("prepared_url", sa.String(512)))
    op.add_column("assignment_sro_effect", sa.Column("save_started_at", sa.DateTime(timezone=True)))
    op.create_unique_constraint("uq_assignment_sro_effect_prepared_url", "assignment_sro_effect", ["prepared_url"])


def downgrade():
    op.execute("LOCK TABLE assignment_sro_effect IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM assignment_sro_effect
                   WHERE prepared_url IS NOT NULL OR save_started_at IS NOT NULL) THEN
            RAISE EXCEPTION 'SRO assignment preview receipts require a forward migration';
        END IF;
    END $$""")
    op.drop_constraint("uq_assignment_sro_effect_prepared_url", "assignment_sro_effect", type_="unique")
    op.drop_column("assignment_sro_effect", "save_started_at")
    op.drop_column("assignment_sro_effect", "prepared_url")
