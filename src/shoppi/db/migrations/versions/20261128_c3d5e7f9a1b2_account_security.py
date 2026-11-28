"""account security: confirmed email addresses, one-time links, and what a scheduling override covers

- users.email_verified_at: set once the mailbox is shown to belong to the account
  (existing accounts start as NULL: nobody has shown it yet)
- auth_tokens: one-time links for finishing a sign-up and resetting a password
- job_assignments.override_codes: the rules a manager's override covers. Jobs
  overridden before this have NULL and keep the old meaning (any overridable rule)

The schema change is additive. Rolling the code back after this release has run
is not entirely clean, though: passwords set or used under it are stored in a
new hash format the previous release can't read (those users would need a reset).

Revision ID: c3d5e7f9a1b2
Revises: 8a1f0c2d4e6b
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c3d5e7f9a1b2"
down_revision = "8a1f0c2d4e6b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("job_assignments", sa.Column("override_codes", postgresql.ARRAY(sa.Text()), nullable=True))
    op.create_table(
        "auth_tokens",
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("token_hash"),
    )
    op.create_index(op.f("ix_auth_tokens_user_id"), "auth_tokens", ["user_id"], unique=False)
    op.create_index(op.f("ix_auth_tokens_email"), "auth_tokens", ["email"], unique=False)
    # Assistant conversations now expire some time after they were last used, counted
    # from chat_threads.updated_at. Until this release nothing kept that column up to
    # date (it still holds the day each conversation began), so start every existing
    # conversation's clock now rather than delete ones that were in use last week.
    # (The table's trigger sets updated_at to now() on any change.)
    op.execute("UPDATE chat_threads SET updated_at = now()")


def downgrade() -> None:
    op.drop_index(op.f("ix_auth_tokens_email"), table_name="auth_tokens")
    op.drop_index(op.f("ix_auth_tokens_user_id"), table_name="auth_tokens")
    op.drop_table("auth_tokens")
    op.drop_column("job_assignments", "override_codes")
    op.drop_column("users", "email_verified_at")
