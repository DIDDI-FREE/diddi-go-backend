"""FISSA search trace: searches, daily summary, link on quotes (ticket 282).

Only additions. `ride_quotes.fissa_search_id` has no foreign key on purpose: the retention
deletes old searches and must not be blocked by a quote.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None

_COUNTS = ("searches", "with_available_offer", "quoted", "ordered", "completed", "cancelled")


def upgrade() -> None:
    op.create_table(
        "fissa_searches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pickup_lat", sa.Numeric(6, 3), nullable=False),
        sa.Column("pickup_lng", sa.Numeric(6, 3), nullable=False),
        sa.Column("dropoff_lat", sa.Numeric(6, 3), nullable=False),
        sa.Column("dropoff_lng", sa.Numeric(6, 3), nullable=False),
        sa.Column("offers_count", sa.Integer(), nullable=False),
        sa.Column("any_available", sa.Boolean(), nullable=False),
        sa.Column("offers", postgresql.JSONB(), nullable=False),
        sa.Column("response_ms", sa.Integer(), nullable=False),
        schema="ride",
    )
    op.create_index("ix_fissa_searches_created_at", "fissa_searches", ["created_at"], schema="ride")
    op.create_table(
        "fissa_daily_summary",
        sa.Column("day", sa.Date(), primary_key=True),
        *[sa.Column(name, sa.Integer(), nullable=False) for name in _COUNTS],
        schema="ride",
    )
    op.add_column(
        "ride_quotes",
        sa.Column("fissa_search_id", postgresql.UUID(as_uuid=True), nullable=True),
        schema="ride",
    )
    op.create_index("ix_ride_quotes_fissa_search_id", "ride_quotes", ["fissa_search_id"], schema="ride")


def downgrade() -> None:
    op.drop_index("ix_ride_quotes_fissa_search_id", table_name="ride_quotes", schema="ride")
    op.drop_column("ride_quotes", "fissa_search_id", schema="ride")
    op.drop_table("fissa_daily_summary", schema="ride")
    op.drop_index("ix_fissa_searches_created_at", table_name="fissa_searches", schema="ride")
    op.drop_table("fissa_searches", schema="ride")
