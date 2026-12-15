"""Stop only the exact two processes started from the original Mac project."""

import argparse
import os
import signal
import subprocess
import time
from pathlib import Path

runtime = Path.cwd() / ".runtime"


def command(pid):
    return subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True
    ).stdout.strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    targets = []
    for name, suffix in (("panel", "-m admin"), ("bot", "main.py")):
        pid = int((runtime / f"{name}.pid").read_text())
        expected = f"{runtime}/venv/bin/python {suffix}"
        if pid <= 1 or command(pid) != expected:
            raise SystemExit(
                f"{name} запущен иначе или уже остановлен. Сверьте процессы вручную."
            )
        targets.append((pid, expected))
        print(f"{name} · PID {pid} подтверждён")
    if not args.apply:
        print("Проверка без остановки.")
        return
    for pid, expected in targets:
        if command(pid) != expected:
            raise SystemExit("Процесс изменился. Остановка прервана.")
        os.kill(pid, signal.SIGINT)
        for _ in range(300):
            if command(pid) != expected:
                break
            time.sleep(0.2)
        else:
            raise SystemExit("Не удалось дождаться штатной остановки.")
    print("Остановлены панель и бот. База продолжает работать.")


if __name__ == "__main__":
    main()
