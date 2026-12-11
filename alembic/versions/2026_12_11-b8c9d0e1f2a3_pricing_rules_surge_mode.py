"""Pricing rules: `surge_mode` (ticket 502, follow-up of 483).

Only an addition. `floor` is what every rule did until now (the stored surge is compared with
traffic and demand, the highest wins). `fixed` makes the stored value REPLACE traffic and demand,
so an operator can switch the surge off (1.00). Existing rows get `floor`: no price changes.
"""

from alembic import op
import sqlalchemy as sa


revision = "b8c9d0e1f2a3"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pricing_rules",
        sa.Column("surge_mode", sa.String(length=10), nullable=False, server_default="floor"),
        schema="ride",
    )
    op.create_check_constraint(
        "pricing_rules_surge_mode_check",
        "pricing_rules",
        "surge_mode IN ('floor', 'fixed')",
        schema="ride",
    )


def downgrade() -> None:
    op.drop_constraint("pricing_rules_surge_mode_check", "pricing_rules", schema="ride", type_="check")
    op.drop_column("pricing_rules", "surge_mode", schema="ride")
