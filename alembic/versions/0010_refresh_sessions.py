"""Refresh tokens that work once.

`refresh_sessions`: one row per issued refresh token, so a used one can be
refused. Tokens issued before this have no row; each is accepted one last time
(`database.spend_refresh_session`), so nobody is signed out by the upgrade.

Idempotent, like 0002-0009: `initialize_db()` runs `create_all()` first.

Revision ID: 0010_refresh_sessions
Revises: 0009_multiple_groq_keys
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "0010_refresh_sessions"
down_revision = "0009_multiple_groq_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "refresh_sessions" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "refresh_sessions",
        sa.Column("jti", sa.String(48), primary_key=True),
        sa.Column("family_id", sa.String(32), nullable=False),
        sa.Column("user_id", sa.String(32),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("revoked_at", sa.Integer()),
    )
    op.create_index("ix_refresh_sessions_family_id", "refresh_sessions", ["family_id"])
    op.create_index("ix_refresh_sessions_user_id", "refresh_sessions", ["user_id"])


def downgrade() -> None:
    if "refresh_sessions" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("refresh_sessions")
