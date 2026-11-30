"""remote memory reviews: owner review of memories saved through the public door

A memory saved through the public `remote` surface starts UNCONFIRMED: every
read flags it until the owner confirms or rejects it from the tailnet `main`
surface (work item 4a5c16d8). The review state lives in a LOCAL side table keyed
by the memory `name` — no column on `memories` and no change to the replicated
register or its payloads.

Additive only: one new table, no existing table touched.

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-11-30

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "remote_memory_reviews",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("remote_memory_reviews")
