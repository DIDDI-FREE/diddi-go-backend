"""Backoffice audit: `request_id` becomes text (ticket 179, decision D8).

`X-Request-ID` is any `[A-Za-z0-9._-]{1,128}`, not only a UUID. Existing UUID values are kept
(written as text). Downgrade works only while every stored value is still a UUID.
"""

from alembic import op
import sqlalchemy as sa


revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "backoffice_events",
        "request_id",
        schema="audit",
        type_=sa.String(length=128),
        existing_nullable=False,
        postgresql_using="request_id::text",
    )


def downgrade() -> None:
    op.alter_column(
        "backoffice_events",
        "request_id",
        schema="audit",
        type_=sa.UUID(),
        existing_nullable=False,
        postgresql_using="request_id::uuid",
    )
