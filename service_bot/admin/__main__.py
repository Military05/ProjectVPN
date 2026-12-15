"""Run a single same-origin site on loopback. Terminate external TLS at a trusted proxy."""

import os

import uvicorn

from .app import create_app

if __name__ == "__main__":
    os.umask(0o077)
    uvicorn.run(
        create_app(),
        host="127.0.0.1",
        port=int(os.getenv("ADMIN_PORT", "8765")),
        access_log=False,
        proxy_headers=False,
        server_header=False,
        limit_concurrency=64,
        # Uvicorn closes listeners first, drains HTTP requests, then runs
        # the lifespan shutdown hook. Keep time for transaction rollback.
        timeout_graceful_shutdown=5,
    )
