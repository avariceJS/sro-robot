"""Store official court package files and staff review independently of drafts."""

from alembic import op
import sqlalchemy as sa


revision = "20261209_assignment_documents"
down_revision = "20261208_rejected_manual_inn"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "assignment_document",
        sa.Column("assignment_id", sa.Integer(), sa.ForeignKey("assignment_draft.id"), primary_key=True),
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("scope_digest", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("original_docx", sa.LargeBinary(), nullable=True),
        sa.Column("pdf", sa.LargeBinary(), nullable=False),
        sa.Column("case_check", sa.String(16), nullable=False),
        sa.Column("uploaded_by_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_by_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("signed_on", sa.Date(), nullable=True),
        sa.Column("valid_through", sa.Date(), nullable=True),
    )


def downgrade():
    # These bytes may be the only retained originals of employee uploads.
    op.execute("LOCK TABLE assignment_document IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM assignment_document) THEN
            RAISE EXCEPTION 'Court package originals require a forward migration';
        END IF;
    END $$""")
    op.drop_table("assignment_document")
