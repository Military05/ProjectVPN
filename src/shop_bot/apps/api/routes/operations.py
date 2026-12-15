"""Receive bounded Alertmanager state transitions. Never persist arbitrary annotations."""
from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from shop_bot.core.security import require_admin_token
from shop_bot.core.telemetry import private_file

router = APIRouter(tags=["operations"])
ALERTS = {
    "ProjectVPNDeliveryLate": ("delivery", "Доступ не выдан за 5 минут", "Откройте «Места» и проверьте старейший заказ."),
    "ProjectVPNNoSeats": ("capacity", "Нет доступных узлов", "Проверьте свежесть данных, состояние серверов и квоты."),
    "ProjectVPNWorkerStale": ("infrastructure", "Нет свежего отчёта worker", "Проверьте процесс, очередь Redis и подключение к БД."),
    "ProjectVPNRefundStalled": ("payments", "Подтверждённый возврат не обработан", "Сопоставьте событие с проводкой в «Сверке»."),
    "ProjectVPNBackupUnavailable": ("infrastructure", "Архив недоступен", "Проверьте хранилище и получателя WAL."),
    "ProjectVPNRecoveryPointOverdue": ("infrastructure", "Просрочена точка восстановления", "Проверьте непрерывность WAL и журналы агентов."),
    "ProjectVPNBackupScrubFailed": ("infrastructure", "Архив не прошёл глубокую проверку", "Сохраните предыдущую цепочку и проверьте копию."),
    "ProjectVPNBackupWindow": ("infrastructure", "Неполная глубина хранения", "Проверьте даты доступных копий и интервалы между точками."),
    "ProjectVPNAgentDown": ("capacity", "Агент не отвечает", "Проверьте доступность и свежесть состояния агента."),
}
_TABLE = """
    CREATE TABLE IF NOT EXISTS operational_alerts (
        name TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL
    )
"""


_ACKS = """
    CREATE TABLE IF NOT EXISTS operational_acknowledgements (
        name TEXT PRIMARY KEY, started REAL NOT NULL, actor TEXT NOT NULL, taken REAL NOT NULL
    )
"""


class AcknowledgeAlert(BaseModel, extra="forbid", str_strip_whitespace=True):
    started: float = Field(gt=0, allow_inf_nan=False)
    operator: str = Field(min_length=1, max_length=80)


def _acknowledge(path: Path, name: str, action: AcknowledgeAlert) -> bool:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return False
    with contextlib.closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute(_ACKS)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT started,ended FROM operational_alerts WHERE name=?", (name,)).fetchone()
        if row != (action.started, None):
            return False
        previous = db.execute("SELECT actor FROM operational_acknowledgements WHERE name=? AND started=?",
                              (name, action.started)).fetchone()
        if previous:
            return previous[0] == action.operator
        now = time.time()
        db.execute("INSERT OR REPLACE INTO operational_acknowledgements VALUES (?,?,?,?)",
                   (name, action.started, action.operator, now))
        db.execute("UPDATE operational_alerts SET updated=? WHERE name=?", (now, name))
        return True


def _apply(path: Path, events: list[tuple[str, float, float | None]], days: int) -> int:
    private_file(path)
    now = time.time()
    with contextlib.closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute(_TABLE)
        db.execute(_ACKS)
        db.execute("DELETE FROM operational_alerts WHERE ended IS NOT NULL AND updated < ?", (now - days * 86400,))
        before = db.total_changes
        db.executemany("""
            INSERT INTO operational_alerts(name,started,ended,updated) VALUES (?,?,?,?)
            ON CONFLICT(name) DO UPDATE SET started=excluded.started, ended=excluded.ended, updated=excluded.updated
             WHERE excluded.started > operational_alerts.started OR
               (excluded.started=operational_alerts.started AND operational_alerts.ended IS NULL AND excluded.ended IS NOT NULL)
        """, [(name, start, end, now) for name, start, end in events])
        changed = db.total_changes - before
        db.execute("""DELETE FROM operational_acknowledgements
                      WHERE NOT EXISTS (SELECT 1 FROM operational_alerts a
                          WHERE a.name=operational_acknowledgements.name
                            AND a.started=operational_acknowledgements.started)""")
        return changed


def _read(path: Path, days: int) -> list[dict[str, Any]]:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return []
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='operational_alerts'").fetchone():
            return []
        owners = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='operational_acknowledgements'").fetchone():
            owners = {(n, s): {"operator": op, "taken": at} for n, s, op, at in db.execute(
                "SELECT name,started,actor,taken FROM operational_acknowledgements"
            )}
        rows = db.execute("""
            SELECT name,started,ended,updated FROM operational_alerts
             WHERE ended IS NULL OR updated>=? ORDER BY ended IS NOT NULL,updated DESC
        """, (time.time() - days * 86400,)).fetchall()
    return [
        {"name": name, "started": start, "ended": end, "updated": updated,
         "acknowledgement": owners.get((name, start)),
         "status": "resolved" if end else "firing", "dashboard": "pv-" + ALERTS[name][0],
         "title": ALERTS[name][1], "action": ALERTS[name][2]}
        for name, start, end, updated in rows if name in ALERTS
    ]


def _parse(payload: Any) -> list[tuple[str, float, float | None]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list) or not 1 <= len(payload["alerts"]) <= 64:
        raise ValueError("Invalid group")
    result = []
    for item in payload["alerts"]:
        name = item["labels"]["alertname"]
        if name not in ALERTS or item["status"] not in ("firing", "resolved"):
            raise ValueError("Unknown group")
        start = datetime.fromisoformat(item["startsAt"])
        end = datetime.fromisoformat(item["endsAt"]) if item["status"] == "resolved" else None
        if not start.tzinfo or not 0 < start.timestamp() <= time.time() + 300 or (end and (
            not end.tzinfo or end < start or end.timestamp() > time.time() + 300
        )):
            raise ValueError("Invalid time")
        result.append((name, start.timestamp(), end.timestamp() if end else None))
    return result


@router.post("/internal/operations/alerts")
async def receive_alerts(request: Request, authorization: str = Header(default="")) -> dict[str, int]:
    settings = request.app.state.settings
    if not settings.ops_enabled or not settings.ops_alert_token_file or not settings.ops_log_path:
        raise HTTPException(404, "Receiver disabled")
    try:
        token = await asyncio.to_thread(Path(settings.ops_alert_token_file).read_bytes)
    except OSError:
        raise HTTPException(503, "Receiver unavailable") from None
    token = token.strip()
    if len(token) < 32 or not secrets.compare_digest(authorization.encode(), b"Bearer " + token):
        raise HTTPException(401, "Invalid alert credential")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 131072:
            raise HTTPException(413, "Alert group too large")
        body.extend(chunk)
    try:
        events = _parse(json.loads(body))
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise HTTPException(422, "Invalid alert group") from None
    try:
        changed = await asyncio.to_thread(_apply, Path(settings.ops_log_path), events, settings.ops_retention_days)
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Alert store unavailable") from None
    return {"updated": changed}


@router.post("/admin/operations/alerts/{name}/acknowledge", dependencies=[Depends(require_admin_token)])
async def acknowledge_alert(name: str, action: AcknowledgeAlert, request: Request) -> dict[str, bool]:
    settings = request.app.state.settings
    if name not in ALERTS or not settings.ops_enabled or not settings.ops_alert_token_file or not settings.ops_log_path:
        raise HTTPException(404, "Alert not available")
    try:
        taken = await asyncio.to_thread(_acknowledge, Path(settings.ops_log_path), name, action)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Alert store unavailable") from None
    if not taken:
        raise HTTPException(409, "Alert changed or was already acknowledged")
    return {"acknowledged": True}


@router.get("/admin/operations/alerts", dependencies=[Depends(require_admin_token)])
async def list_alerts(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    enabled = bool(settings.ops_enabled and settings.ops_alert_token_file and settings.ops_log_path)
    try:
        alerts = (await asyncio.to_thread(_read, Path(settings.ops_log_path), settings.ops_retention_days)
                  if enabled else [])
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Alert store unavailable") from None
    url = settings.ops_grafana_url
    public = str(url).rstrip("/") if url and not (url.username or url.password or url.query or url.fragment) else ""
    return {"enabled": enabled, "alerts": alerts, "grafana": public}
