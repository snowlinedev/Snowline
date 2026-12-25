"""decision source mark: where each decision was written from (Snowline#386)

Adds `decisions.source_kind` (`typed` | `remote` | `musher`) and
`decisions.source_run_id` (the Musher run id), both nullable: a decision
written before this change has no recorded source.

One-time clear of the retired owner-review flow (decision 5331f8af: remote
sessions have full authority, every write is marked by source, there is no
confirm step):

  * every decision with a review row (unconfirmed, confirmed or rejected) was
    written through the remote surface, so it gets `source_kind = 'remote'`;
  * the unconfirmed and confirmed review rows are deleted (they no longer
    change any read - an unconfirmed decision was already in force, only
    flagged);
  * rejected rows stay: those decisions stay hidden, and the #373 rule about
    a rejected superseder keeps reading them.
  * every other decision keeps `source_kind = NULL` ("not recorded"); old rows
    are NOT backfilled as typed.

Existing rows converge on both instances of a pair, in either order: the review rows are
replicated state, so each side derives the same result from its own copy,
and a review event still in flight from a peer on the older code is applied
by the new code to the same end state (`decisions.merge_remote_review`). The
UPDATE only fills a NULL source, so re-running it changes nothing. (A NEW
decision written on an upgraded instance while its peer still runs the older
code keeps its mark only on the upgraded side: the older side drops the key
and the decision is never re-sent. Upgrade both sides together.)

Downgrade restores a `confirmed` review row for every `remote` decision that
has none (so the older code reads it in force, not unconfirmed) and drops the
columns.

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-24

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9d0e1f2a3b4"
down_revision: str | None = "b8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("decisions", sa.Column("source_kind", sa.String(), nullable=True))
    op.add_column("decisions", sa.Column("source_run_id", sa.String(), nullable=True))
    op.execute(
        "UPDATE decisions SET source_kind = 'remote' "
        "WHERE source_kind IS NULL "
        "AND id IN (SELECT decision_id FROM remote_decision_reviews)"
    )
    op.execute("DELETE FROM remote_decision_reviews WHERE state <> 'rejected'")
    op.create_index(
        "ix_decisions_source_recorded",
        "decisions",
        ["source_kind", "recorded_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_decisions_source_recorded", table_name="decisions")
    op.execute(
        "INSERT INTO remote_decision_reviews (decision_id, state, recorded_at, reviewed_at) "
        "SELECT d.id, 'confirmed', d.recorded_at, now() FROM decisions d "
        "WHERE d.source_kind = 'remote' AND NOT EXISTS ("
        "SELECT 1 FROM remote_decision_reviews r WHERE r.decision_id = d.id)"
    )
    op.drop_column("decisions", "source_run_id")
    op.drop_column("decisions", "source_kind")
