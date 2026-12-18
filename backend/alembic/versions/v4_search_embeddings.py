"""The embedding cache search by meaning keeps: one vector per Thing, and the digest of what was sent.

Issue #1948. ``backend.search`` embeds a Thing the first time a search covers it and again only
when its text changes, which the digest of the model and the text sent tells it. The vectors are
search bookkeeping derived from the graph, not graph state, so nothing here is journalled; a row
goes with its Thing. Additive: nothing existing is touched.

Revision ID: v4_search_embeddings
Revises: v4_refresh_token_users
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "v4_search_embeddings"
down_revision: str | None = "v4_refresh_token_users"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "search_embeddings",
        sa.Column(
            "thing_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("things.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("embedding", postgresql.ARRAY(sa.REAL()), nullable=False),
        sa.Column("embedded_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("search_embeddings")
