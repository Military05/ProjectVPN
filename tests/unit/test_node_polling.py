import asyncio

import httpx
import pytest

from shop_bot.apps.worker.main import WorkerSettings, interval_cron_kwargs, sync_node_status_job
from shop_bot.core.config import Settings
from shop_bot.domain.node_health import NodeHealthSnapshot
from shop_bot.infrastructure.nodes.client import NodeApiClient


def test_worker_polls_immediately_and_at_the_configured_interval() -> None:
    job, = (job for job in WorkerSettings.cron_jobs if job.coroutine is sync_node_status_job)
    assert job.run_at_startup
    assert job.minute == interval_cron_kwargs(WorkerSettings.settings.node_status_sync_interval_seconds)["minute"]
    with pytest.raises(ValueError, match="node_status_sync_interval_seconds"):
        Settings(node_status_sync_interval_seconds=45)


@pytest.mark.parametrize("response_code", [404, 405, 401, 500])
async def test_only_unsupported_snapshot_routes_use_three_parallel_calls(response_code: int) -> None:
    paths = []
    barrier = asyncio.Barrier(3)

    class Client(NodeApiClient):
        async def _request(self, *, path, **kwargs):
            paths.append(path)
            if path == "/agent/snapshot":
                response = httpx.Response(response_code, request=httpx.Request("GET", "https://node.test"))
                response.raise_for_status()
            await asyncio.wait_for(barrier.wait(), 2)
            return {
                "/agent/health": {"status": "ok"},
                "/agent/status": {"status": "online"},
                "/agent/capabilities": {"supports": {}},
            }[path]

    client = Client(Settings())
    if response_code in {404, 405}:
        snapshot = await client.get_snapshot(node={"node_id": 1}, credential={})
        assert snapshot.health_status == "online" and snapshot.capacity.max_clients is None
        assert sorted(paths) == ["/agent/capabilities", "/agent/health", "/agent/snapshot", "/agent/status"]
    else:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_snapshot(node={"node_id": 1}, credential={})
        assert paths == ["/agent/snapshot"]


@pytest.mark.parametrize("status", [{}, {"status": "online", "max_clients": 0},
                                    {"status": "online", "active_clients": -1}])
def test_malformed_snapshot_cannot_mark_node_online(status) -> None:
    with pytest.raises(ValueError):
        NodeHealthSnapshot.from_payload({"health": {"status": "ok"}, "status": status})
