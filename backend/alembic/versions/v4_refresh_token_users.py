"""Live refresh tokens name their account by reference rather than holding its email and subject.

Issue #1825 (SEC-025). A live ``mcp_refresh_tokens`` row kept the owner's Google ``subject`` and
``email`` in plaintext, because the refresh grant re-checks ``ALLOWED_EMAILS`` and mints the next
JWT from them. ``backend.oauth_state`` now keeps each account once, in ``mcp_users``, and a refresh
token names it by an opaque ``user_id`` that the grant resolves at refresh time. This revision
creates ``mcp_users``, gives every live token's account a row there — the newest email when one
account's tokens disagree — points each live token at it, and only then drops the two plaintext
columns. Consumed tokens already held neither (#1715) and get no reference. The drop is
data-preserving: every identity a live token held is in ``mcp_users`` before the columns go, in the
same transaction, so no connector re-authorises.

Revision ID: v4_refresh_token_users
Revises: v4_revoked_tokens
Create Date: 2026-12-16
"""

# reli:allow-destructive-ddl

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "v4_refresh_token_users"
down_revision: str | None = "v4_revoked_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mcp_users",
        sa.Column("user_id", sa.Text(), primary_key=True),
        sa.Column("subject", sa.Text(), nullable=False, unique=True),
        sa.Column("email", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.add_column("mcp_refresh_tokens", sa.Column("user_id", sa.Text(), nullable=True))
    op.execute(
        "INSERT INTO mcp_users (user_id, subject, email)"
        " SELECT DISTINCT ON (subject) gen_random_uuid()::text, subject, email FROM mcp_refresh_tokens"
        " WHERE consumed_at IS NULL AND subject IS NOT NULL ORDER BY subject, expires_at DESC"
    )
    op.execute(
        "UPDATE mcp_refresh_tokens t SET user_id = u.user_id FROM mcp_users u"
        " WHERE t.consumed_at IS NULL AND t.subject = u.subject"
    )
    op.drop_column("mcp_refresh_tokens", "subject")
    op.drop_column("mcp_refresh_tokens", "email")


def downgrade() -> None:
    op.add_column("mcp_refresh_tokens", sa.Column("subject", sa.Text(), nullable=True))
    op.add_column("mcp_refresh_tokens", sa.Column("email", sa.Text(), nullable=True))
    op.execute(
        "UPDATE mcp_refresh_tokens t SET subject = u.subject, email = u.email FROM mcp_users u"
        " WHERE t.user_id = u.user_id"
    )
    op.drop_column("mcp_refresh_tokens", "user_id")
    op.drop_table("mcp_users")
