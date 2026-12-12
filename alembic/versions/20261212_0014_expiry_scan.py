"""Persistent expiry sweep progress and shared minute budgets."""
from alembic import op
import sqlalchemy as sa


revision = "20261212_0014"
down_revision = "20261212_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vpn_expiry_scan",
        sa.Column("scan_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("after_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reads", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("repairs", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint("scan_id = 1", name="singleton"),
        sa.CheckConstraint("after_id >= 0 AND reads >= 0 AND repairs >= 0", name="nonnegative"),
    )
    op.create_index(
        "idx_vpn_expiry_states_priority", "vpn_expiry_states",
        ["status", "updated_at", "vpn_configuration_id"],
    )
    op.create_index(
        "idx_vpn_expiry_states_deadline", "vpn_expiry_states",
        ["desired_expires_at", "vpn_configuration_id"],
    )
    op.create_index(
        "idx_vpn_expiry_active", "vpn_configurations", ["vpn_configuration_id"],
        postgresql_where=sa.text("status = 'active' AND desired_state = 'active'"),
    )


def downgrade() -> None:
    # Only the sweep position and minute budget are disposable. All observations,
    # audit events, pending tasks and retirement markers remain in the 0013 schema.
    op.drop_index("idx_vpn_expiry_active", table_name="vpn_configurations")
    op.drop_index("idx_vpn_expiry_states_deadline", table_name="vpn_expiry_states")
    op.drop_index("idx_vpn_expiry_states_priority", table_name="vpn_expiry_states")
    op.drop_table("vpn_expiry_scan")
