"""Fence assignment creation and numbered practitioner exports across workers."""

from alembic import op
import sqlalchemy as sa


revision = "20261214_sro_effect"
down_revision = "20261209_assignment_documents"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "assignment_sro_effect",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("assignment_id", sa.Integer(), sa.ForeignKey("assignment_draft.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("operation", sa.String(24), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.execute("LOCK TABLE assignment_sro_effect IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM assignment_sro_effect) THEN
            RAISE EXCEPTION 'SRO operation receipts require a forward migration';
        END IF;
    END $$""")
    op.drop_table("assignment_sro_effect")
