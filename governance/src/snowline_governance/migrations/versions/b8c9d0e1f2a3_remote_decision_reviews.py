"""remote decision reviews: owner review of decisions recorded through the public door

A decision recorded through the public `remote` surface starts UNCONFIRMED:
every read flags it until the owner confirms or rejects it from the tailnet
`main` surface (work item 4a5c16d8). The review state lives in a LOCAL side
table keyed by `decision_id` (a plain value, no FK) — no column on `decisions`
and no change to any replication payload or the contract.

Additive only: one new table, no existing table touched.

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-11-30

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8c9d0e1f2a3"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "remote_decision_reviews",
        sa.Column("decision_id", sa.Uuid(), primary_key=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("remote_decision_reviews")
