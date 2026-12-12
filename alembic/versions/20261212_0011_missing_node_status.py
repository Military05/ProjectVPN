"""Make pre-existing nodes without a status row eligible for their first probe."""
from alembic import op

revision = "20261212_0011"
down_revision = "20260913_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        INSERT INTO node_status (node_id, health_status, last_seen_at, last_failed_at)
        SELECT n.node_id, 'unknown', n.last_seen_at, n.last_failed_at
        FROM nodes AS n
        WHERE NOT EXISTS (SELECT 1 FROM node_status AS s WHERE s.node_id = n.node_id)
        ON CONFLICT (node_id) DO NOTHING
    """)


def downgrade() -> None:
    # Rows may already contain live health data and are valid on 0010.
    pass
