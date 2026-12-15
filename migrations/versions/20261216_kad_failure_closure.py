"""Preserve employee-specific decisions on failed KAD intake."""

import sqlalchemy as sa
from alembic import op


revision = "20261216_kad_failure_closure"
down_revision = "20261214_assignment_photo"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "kad_failure_closure",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("task.id"), primary_key=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    op.execute("LOCK TABLE kad_failure_closure IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM kad_failure_closure) THEN
            RAISE EXCEPTION 'Personal KAD closure records require a forward migration';
        END IF;
    END $$""")
    op.drop_table("kad_failure_closure")
