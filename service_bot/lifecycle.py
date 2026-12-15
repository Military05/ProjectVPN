"""Process lifecycle, bounded drain and observations from actual worker loops."""

import asyncio
import json
import logging
import os
import signal
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

logger = logging.getLogger(__name__)
_runtime = ContextVar("family_runtime", default=None)
DRAIN_SECONDS = 5.5


def tick():
    """Call before taking the next work item, never between send and receipt."""
    runtime = _runtime.get()
    if runtime is None:
        return True
    if runtime.stop.is_set():
        return False
    worker = asyncio.current_task().get_name()
    if worker in runtime.data["workers"]:
        runtime.data["workers"][worker] = time.time()
    return True


def progress(event):
    runtime = _runtime.get()
    if runtime is not None:
        runtime.data[event] = time.time()
        if event == "poll":
            runtime.data["telegram_retry_until"] = 0


async def sleep(seconds, *, rate_limit=False):
    """Interrupt idle workers immediately on SIGTERM or SIGINT."""
    runtime = _runtime.get()
    if runtime is None:
        await asyncio.sleep(seconds)
        return
    worker = asyncio.current_task().get_name()
    if rate_limit:
        until = time.time() + seconds
        if worker == "poll":
            runtime.data["telegram_retry_until"] = until
        else:
            runtime.data["worker_retry_until"][worker] = until
    try:
        await asyncio.wait_for(runtime.stop.wait(), timeout=max(0, seconds))
    except TimeoutError:
        pass
    finally:
        if rate_limit and worker != "poll":
            runtime.data["worker_retry_until"].pop(worker, None)


@contextmanager
def idle_poll():
    """Only a blocked getUpdates may be cancelled immediately, never dispatch."""
    runtime = _runtime.get()
    if runtime is not None:
        runtime.receiver = asyncio.current_task()
    try:
        yield
    finally:
        if runtime is not None:
            runtime.receiver = None


class Runtime:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.stop = asyncio.Event()
        self.receiver = None
        self.data = {
            "pid": os.getpid(),
            "started": time.time(),
            "state": "starting",
            "workers": {},
            "worker_retry_until": {},
            "poll": 0,
            "update": 0,
            "telegram_retry_until": 0,
            "payments_ok": 0,
        }
        self.write_error = False

    def shutdown(self):
        if self.stop.is_set():
            return
        self.stop.set()
        self.publish("stopping")
        if self.receiver is not None:
            self.receiver.cancel()

    @contextmanager
    def activate(self, *, signals=True):
        token = _runtime.set(self)
        loop = asyncio.get_running_loop()
        handled = []
        try:
            if signals:
                for signum in (signal.SIGTERM, signal.SIGINT):
                    loop.add_signal_handler(signum, self.shutdown)
                    handled.append(signum)
            yield
        finally:
            for signum in handled:
                loop.remove_signal_handler(signum)
            _runtime.reset(token)

    def publish(self, state):
        self.data.update(state=state, timestamp=time.time())
        if self.path is None:
            return
        # The dedicated directory is writable by the bot only. No customer data,
        # Telegram IDs, payloads or secrets are ever recorded.
        temp = self.path.with_suffix(".tmp")
        try:
            temp.write_text(json.dumps(self.data), encoding="ascii")
            os.replace(temp, self.path)
            self.write_error = False
        except OSError as exc:
            if not self.write_error:
                logger.warning("Heartbeat write failed (%s)", type(exc).__name__)
            self.write_error = True

    async def heartbeat(self):
        while not self.stop.is_set():
            self.publish(self.data["state"])
            await sleep(5)

    async def workers(self, jobs):
        """Any failed worker must release the poller's session before reconnect."""
        self.data.update(
            workers={name: 0 for name in jobs if name != "poll"},
            worker_retry_until={},
            poll=0,
            telegram_retry_until=0,
        )
        self.publish("running")
        tasks = [asyncio.create_task(job, name=name) for name, job in jobs.items()]
        stopping = asyncio.create_task(self.stop.wait())
        try:
            done, _ = await asyncio.wait(
                [*tasks, stopping], return_when=asyncio.FIRST_COMPLETED
            )
            if self.stop.is_set():
                # Leave room for cancellation, ROLLBACK and TLS close before
                # systemd's 9-second deadline. Unstarted work stays in the DB.
                await asyncio.wait(tasks, timeout=DRAIN_SECONDS)
                return
            for task in done:
                if not task.cancelled():
                    task.result()
            raise RuntimeError("Background task exited unexpectedly")
        finally:
            for task in [stopping, *tasks]:
                if not task.done():
                    task.cancel()
            await asyncio.gather(stopping, *tasks, return_exceptions=True)
