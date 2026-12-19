"""Add the subject-effective index for pricing revision reads.

Revision discovery reads a binding's revisions ordered by subject and
effective date, so this additive, non-unique index serves those reads. Dropping
this revision drops only an index; no row or column is lost.
"""

from alembic import op

revision = "20261218_000020"
down_revision = "20261123_000019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the subject-effective pricing snapshot index."""
    op.create_index(
        "ix_pricing_snapshots_subject_effective",
        "pricing_snapshots",
        [
            "service_kind",
            "provider_name",
            "model",
            "operation",
            "effective_from",
            "retrieved_at",
        ],
    )


def downgrade() -> None:
    """Drop the subject-effective pricing snapshot index."""
    op.drop_index(
        "ix_pricing_snapshots_subject_effective",
        table_name="pricing_snapshots",
    )
