"""Mapping panel and node tasks from the corresponding database rows."""
from datetime import datetime, timezone
from uuid import UUID

from shop_bot.infrastructure.persistence.sqlalchemy.mappers import (
    node_task_from_row,
    panel_provision_task_from_row,
)


def test_panel_provision_task_from_database_row():
    task = panel_provision_task_from_row({
        "panel_provision_task_id": 41,
        "vpn_configuration_id": 13,
        "subscription_id": 8,
        "vpn_generation": 1,
        "status": "pending",
        "idempotency_key": "test-panel-41",
        "attempts": 0,
        "max_attempts": 5,
        "compensation_required": False,
    })
    assert (task.id, task.vpn_configuration_id, task.subscription_id) == (41, 13, 8)
    assert task.status.value == "pending"
    assert not task.compensation_required


def test_node_task_preserves_journal_retirement():
    retired = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    row = {
        "node_task_id": 71,
        "node_id": 2,
        "task_uuid": UUID(int=1),
        "vpn_configuration_id": 13,
        "subscription_id": 8,
        "vpn_generation": 1,
        "operation": "provision_client",
        "status": "succeeded",
        "idempotency_key": "test-node-71",
        "attempts": 1,
        "max_attempts": 5,
        "journal_retired_at": retired,
    }
    assert node_task_from_row(row).journal_retired_at == retired
    assert node_task_from_row(dict(row, journal_retired_at=None)).journal_retired_at is None
