#!/bin/zsh
set -eu
umask 077
BASE="$(cd "$(dirname "$0")" && pwd)"
cd "$BASE/../ProjectVPN"
exec .venv/bin/python - "$BASE/private-pilot/staging.env" <<'PYTHON'
import json,sys,subprocess
from dotenv import dotenv_values
from pathlib import Path
profile=Path(sys.argv[1])
print("ProjectVPN · Подготовка внешнего стенда\n")
print("Сеть, Telegram и платежи не запускаются.")
print("Файл настроек", profile, "\n")
if not profile.is_file():
    print("Нужен закрытый файл настроек. Локальная бета запускается отдельно.")
    raise SystemExit(1)
result=subprocess.run([sys.executable,"ops/preflight.py","--environment","staging","--profile",profile,
    "--gateway","--initialize-postgres"],capture_output=True,text=True)
try:
    data=json.loads(result.stdout)
    issues={item.upper() for item in data["issues"]}
    if not profile.is_symlink() and profile.stat().st_mode & 0o777==0o600 and "USE_PRIVATE_REGULAR_FILE_0600" not in issues:
        values=dotenv_values(profile, interpolate=False)
        if not values.get("BOT_PUBLIC_USERNAME"):issues.add("BOT_PUBLIC_USERNAME")
        if values.get("VPN_EXPIRY_MODE")!="repair":issues.add("VPN_EXPIRY_MODE")
        if values.get("CAPACITY_DIRECT_QUOTA","0")=="0" and values.get("CAPACITY_MANAGED_NODE_IDS","[]")=="[]":
            issues.add("CAPACITY_MANAGED_NODE_IDS ИЛИ CAPACITY_DIRECT_QUOTA")
except Exception:
    print("Не удалось прочитать результат проверки. Убедитесь, что окружение Python готово.")
    raise SystemExit(1)
if result.returncode==0 and data["configuration_ok"] and not issues:
    print("Настройки прошли локальную проверку.")
    print("До запуска нужна проверка внешних адресов и решение о допуске.")
else:
    print("Внешний запуск пока закрыт. Нужно проверить следующие параметры.\n")
    groups=[
      ("Бот и участники",("BOT_","BETA_","CLOSED_BETA")),
      ("Домен и сертификат",("PILOT_TLS","PILOT_HTTPS","PUBLIC_","UNREADABLE_OR_MISMATCHED_CERTIFICATE")),
      ("Тестовый магазин и возврат",("PAYMENT_","YOOKASSA_","RETURN_","CALLBACK")),
      ("Панель, узел и места",("NODE_","XUI_","PILOT_NEEDS_A_ROUTE","VPN_","CAPACITY")),
      ("Остальные настройки",("",)),
    ]
    for name,prefixes in groups:
        section={item for item in issues if item.startswith(prefixes)}
        if section:
            print("• "+name+"\n  "+", ".join(sorted(section))+"\n")
            issues-=section
    print("Для локального запуска откройте ProjectVPN Bot.command.")
print("Не пересылайте файл настроек или его содержимое.")
PYTHON
