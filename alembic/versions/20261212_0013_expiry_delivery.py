"""Align confirmation with panel precision and track node journal retirement."""
from alembic import op
import sqlalchemy as sa


revision = "20261212_0013"
down_revision = "20261212_0012"
branch_labels = None
depends_on = None

_STATES = "vpn_expiry_states"
_TASKS = "vpn_expiry_tasks"
_EXACT = "observed_expires_at = desired_expires_at"
_MILLIS = f"({_EXACT} OR observed_expires_at = date_trunc('milliseconds', desired_expires_at))"
_CONSTRAINT = """(status = 'no_access' AND desired_expires_at IS NULL)
    OR (desired_expires_at IS NOT NULL AND (
        (status = 'unknown' AND observed_at IS NULL)
        OR (status = 'pending' AND expiry_revision > 0)
        OR (observed_expires_at IS NOT NULL AND (
            (status IN ('confirmed', 'recheck') AND {match})
            OR (status = 'mismatch' AND NOT ({match}))
        ))
    ))"""


def _drop_check() -> None:
    op.drop_constraint(op.f("ck_vpn_expiry_states_status_consistent"), _STATES, type_="check")


def upgrade() -> None:
    _drop_check()
    # Do not silently confirm a historical mismatch at a new level of precision.
    op.execute(f"""UPDATE vpn_expiry_states SET status = 'recheck'
                   WHERE status = 'mismatch' AND {_MILLIS}""")
    op.create_check_constraint("status_consistent", _STATES, _CONSTRAINT.format(match=_MILLIS))
    op.add_column(_TASKS, sa.Column(
        "journal_node_id", sa.BigInteger(),
        sa.ForeignKey("nodes.node_id", onupdate="RESTRICT", ondelete="RESTRICT"),
    ))
    op.add_column(_TASKS, sa.Column("journal_retired_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "retirement", _TASKS,
        "journal_retired_at IS NULL OR (journal_node_id IS NOT NULL AND status IN ('succeeded','failed','cancelled'))",
    )
    op.create_index(
        "idx_vpn_expiry_tasks_retirement", _TASKS, ["vpn_expiry_task_id"],
        postgresql_where=sa.text(
            "journal_node_id IS NOT NULL AND journal_retired_at IS NULL AND status IN ('succeeded','failed','cancelled')"
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE vpn_expiry_states, vpn_expiry_tasks IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM vpn_expiry_tasks WHERE journal_node_id IS NOT NULL
            ) OR EXISTS (
                SELECT 1 FROM vpn_expiry_states WHERE status IN ('confirmed','recheck')
                    AND desired_expires_at <> observed_expires_at
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0013: expiry delivery history would be lost';
            END IF;
        END $$
    """)
    op.drop_index("idx_vpn_expiry_tasks_retirement", table_name=_TASKS)
    op.drop_constraint(op.f("ck_vpn_expiry_tasks_retirement"), _TASKS, type_="check")
    op.drop_column(_TASKS, "journal_retired_at")
    op.drop_column(_TASKS, "journal_node_id")
    _drop_check()
    op.create_check_constraint("status_consistent", _STATES, _CONSTRAINT.format(match=_EXACT))
