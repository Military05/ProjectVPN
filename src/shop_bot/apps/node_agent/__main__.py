from __future__ import annotations

from shop_bot.apps.node_agent.main import create_app
from shop_bot.core.config import get_settings
from shop_bot.core.shutdown import DrainServer


def main() -> None:
    settings = get_settings()
    DrainServer(create_app(), settings).run()


if __name__ == "__main__":
    main()
