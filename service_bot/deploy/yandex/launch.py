"""Read the Telegram token from systemd credentials, never from command arguments."""

import os
import runpy
from pathlib import Path

token = Path(os.environ["CREDENTIALS_DIRECTORY"], "telegram.token").read_text().strip()
if not token:
    raise SystemExit("Токен не настроен")
os.environ["BOT_TOKEN"] = token
runpy.run_module("main", run_name="__main__")
