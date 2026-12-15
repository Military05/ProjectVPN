"""Summarize only the requested project's local Linux services and resource history.

Run on the selected host as a read-only check. No network calls, log dumps or
credential files. The only output is JSON. No package installation is required.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
from datetime import UTC, datetime
from pathlib import Path

MIB = 1024**2
UNITS = {
    "yandex": (
        "family.slice",
        "family-bot.service",
        "family-panel.service",
        "family-db.service",
        "family-api.socket",
        "family-monitor.timer",
        "family-backup.timer",
        "family-offsite.timer",
        "family-restore-check.timer",
        "yc-relay.service",
        "nl-pilot-xray.service",
        "nl-happ-edge.service",
        "projectvpn-api.service",
        "projectvpn-worker.service",
        "postgresql@16-main.service",
        "redis-server.service",
    ),
    "netherlands": (
        "xray.service",
        "nl-pilot-xray.service",
        "nl-happ-subscription.service",
        "nl-happ-accounting.timer",
        "family-external.timer",
        "x-ui.service",
        "projectvpn-agent.service",
    ),
}
PORTS = {
    "yandex": (443, 5432, 6379, 8080, 8443, 8765, 9108, 18080, 18090),
    "netherlands": (443, 8090, 8443, 18090),
}
COMPONENTS = ("python3.12", "docker", "podman", "psql", "redis-server", "sadf")
UNIT_FIELDS = (
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "UnitFileState",
    "NRestarts",
    "MemoryCurrent",
    "MemoryHigh",
    "MemoryMax",
    "MemoryPeak",
    "TasksCurrent",
    "TasksMax",
    "RestrictAddressFamilies",
    "CPUQuotaPerSecUSec",
)


def read(args, timeout=6):
    try:
        r = subprocess.run(
            args,
            capture_output=True,
            check=True,
            timeout=timeout,
            text=True,
            env={
                "LC_ALL": "C",
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            },
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return r.stdout


def unit(name):
    value = read(["systemctl", "show", name, "-p", ",".join(UNIT_FIELDS), "--no-pager"])
    if value is None:
        return {"LoadState": "unknown"}
    values = {
        k: v
        for line in value.splitlines()
        for k, _, v in [line.partition("=")]
        if k in UNIT_FIELDS and re.fullmatch(r"[a-zA-Z0-9._~ -]{1,120}", v)
    }
    if values.get("LoadState") == "not-found":
        return {"LoadState": "not-found"}
    return values


def history():
    # Bound I/O to the latest week, with today's partial day, returning no device/host labels.
    now = datetime.now(UTC)
    paths = sorted(Path("/var/log/sysstat").glob("sa[0-9][0-9]"), key=lambda x: x.stat().st_mtime)
    samples = {}
    for file in paths[-8:]:
        if not file.is_file() or file.is_symlink() or file.stat().st_size > 64 * MIB:
            continue
        data = read(["sadf", "-j", str(file), "--", "-u", "-r", "-b"], timeout=8)
        if not data:
            continue
        try:
            rows = json.loads(data)["sysstat"]["hosts"][0]["statistics"]
        except (ValueError, TypeError, KeyError, IndexError):
            continue
        for row in rows:
            try:
                stamp = row["timestamp"]
                if not stamp["utc"]:
                    continue
                when = datetime.fromisoformat(stamp["date"] + "T" + stamp["time"] + "+00:00")
                if not 0 <= (now - when).total_seconds() < 7 * 86400:
                    continue
                cpu = next(c for c in row["cpu-load"] if c["cpu"] == "all")
                samples[when] = (
                    max(0, 100 - float(cpu["idle"]) - float(cpu["iowait"]) - float(cpu["steal"])),
                    float(cpu["iowait"]),
                    float(cpu["steal"]),
                    float(row["memory"]["avail"]) / 1024,
                    float(row["io"]["tps"]),
                    float(stamp["interval"]),
                )
            except (TypeError, ValueError, KeyError, StopIteration):
                continue
    if not samples:
        return {"samples": 0}
    result = {
        "samples": len(samples),
        "first": min(samples).isoformat(),
        "last": max(samples).isoformat(),
    }
    for i, name in enumerate(
        (
            "cpu_busy_percent",
            "io_wait_percent",
            "steal_percent",
            "available_mib",
            "disk_tps",
            "sample_seconds",
        )
    ):
        values = sorted(x[i] for x in samples.values())
        result[name] = {
            "min": round(values[0], 2),
            "median": round(statistics.median(values), 2),
            "p95": round(values[math.ceil(0.95 * len(values)) - 1], 2),
            "max": round(values[-1], 2),
        }
    return result


def bindings(role):
    # Local kernel inventory for proposed application ports only. Never connect to a listener.
    value = read(["ss", "-H", "-ltn"])
    if value is None:
        return None
    result = {str(p): "free" for p in PORTS[role]}
    for line in value.splitlines():
        bits = line.split()
        if len(bits) < 4:
            continue
        host, _, port = bits[3].rpartition(":")
        if port in result:
            if host in {"127.0.0.1", "[::1]"}:
                if result[port] == "free":
                    result[port] = "loopback"
            else:
                result[port] = "bound"
    return result


def inventory(role):
    mem = {
        row.split(":")[0]: int(row.split()[1]) // 1024
        for row in Path("/proc/meminfo").read_text().splitlines()
        if row.partition(":")[0] in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    }
    system = {
        k: v.strip('"')
        for line in Path("/etc/os-release").read_text().splitlines()
        for k, _, v in [line.partition("=")]
        if k in ("ID", "VERSION_ID")
    }
    disks = {}
    for path in ("/", "/srv/family/root" if role == "yandex" else "/var/lib/family_store"):
        if Path(path).is_dir():
            d = shutil.disk_usage(path)
            disks[path] = {"total_mib": d.total // MIB, "free_mib": d.free // MIB}
    return {
        "role": role,
        "utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "system": system,
        "arch": os.uname().machine,
        "vcpus": os.cpu_count(),
        "memory_mib": mem,
        "disk": disks,
        "synchronized": (
            read(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]) or ""
        ).strip()
        == "yes",
        "installed": {p: bool(shutil.which(p)) for p in COMPONENTS},
        "units": {s: unit(s) for s in UNITS[role]},
        "ports": bindings(role),
        "history": history(),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=UNITS)
    print(json.dumps(inventory(parser.parse_args().role), sort_keys=True, allow_nan=False))
