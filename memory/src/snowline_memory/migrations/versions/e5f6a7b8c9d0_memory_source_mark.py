"""memory source mark: where each memory's latest write came from (Snowline#386)

Adds `memories.source_kind` (`typed` | `remote` | `musher`) and
`memories.source_run_id` (the Musher run id), both nullable: NULL means the
source is not recorded. Memory is a last-writer-wins register, so the mark is
that of the LATEST winning write (it moves with the content).

One-time clear of the retired owner-review flow (decision 5331f8af: remote
sessions have full authority, every write is marked by source, there is no
confirm step), then `remote_memory_reviews` is dropped (memory never had a
`rejected` state: a reject was an ordinary forget):

  * a memory with a review row (unconfirmed or confirmed) whose latest write
    is the remote save that review describes (`recorded_at >= last_event_at`)
    gets `source_kind = 'remote'`;
  * a reviewed memory overwritten LATER by some other write keeps NULL: its
    latest writer is unknown;
  * every other memory keeps NULL ("not recorded"); not backfilled as typed.

Existing rows converge on both instances of a pair, in either order: the review rows and the
register clocks are replicated state, so each side derives the same marks
from its own copy. A review event still in flight from a peer on the older
code is applied by the new code to the same end state (it marks the memory
`remote` only when its latest write's source is not recorded and the review
is not older than that write). The UPDATE only fills NULLs. (A NEW write on
an upgraded instance while its peer still runs the older code keeps its mark
only on the upgraded side, until a later write replaces it; upgrade both
sides together.)

Downgrade recreates the review table with a `confirmed` row for every live
`remote` memory (so the older code reads it in force, unflagged) and drops
the columns.

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-24

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("memories", sa.Column("source_kind", sa.String(), nullable=True))
    op.add_column("memories", sa.Column("source_run_id", sa.String(), nullable=True))
    op.execute(
        "UPDATE memories m SET source_kind = 'remote' "
        "FROM remote_memory_reviews r "
        "WHERE r.name = m.name AND m.source_kind IS NULL "
        "AND r.recorded_at >= m.last_event_at"
    )
    op.drop_table("remote_memory_reviews")
    op.create_index(
        "ix_memories_source_event", "memories", ["source_kind", "last_event_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_memories_source_event", table_name="memories")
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
    op.execute(
        "INSERT INTO remote_memory_reviews (name, state, recorded_at, reviewed_at) "
        "SELECT name, 'confirmed', last_event_at, last_event_at FROM memories "
        "WHERE source_kind = 'remote' AND forgotten IS FALSE"
    )
    op.drop_column("memories", "source_run_id")
    op.drop_column("memories", "source_kind")
