from __future__ import annotations

from collections.abc import Mapping
from typing import Any


async def dispatch_vpn_expiry(container: Any, *, task_id: int) -> Mapping[str, Any]:
    return await container.applications.sync_vpn_expiry.execute(task_id=task_id)


async def dispatch_due_vpn_expiry(container: Any, *, limit: int = 100) -> Mapping[str, int]:
    return await container.applications.sync_vpn_expiry.recover(stale=False, limit=limit)


async def recover_stale_vpn_expiry(container: Any, *, limit: int = 100) -> Mapping[str, int]:
    return await container.applications.sync_vpn_expiry.recover(stale=True, limit=limit)
