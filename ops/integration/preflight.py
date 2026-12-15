"""Verify the candidate with the real service users, without a second bot or polling."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

JAIL = Path("/srv/family/root")
PARENT = JAIL / "opt/family"
LIVE = PARENT / "app"
OPS = Path("/srv/family/reliability")
UNITS = Path("/etc/systemd/system")
PROBE = r"""
import os,sys,asyncio
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,os.getcwd())
from vpn_bridge import private
from vpn_bridge.client import Client,Rejected,Unavailable
from vpn_bridge import routes
async def check():
    if os.environ.get('FAMILY_CHECK_ROLE')=='panel':
        import admin.app
        from admin.settings import Settings
        from admin import vpn
        settings=Settings.load()
        assert settings.vpn.admin and settings.vpn.mode=='private' and len(settings.vpn_admins)==1
        assert settings.cookie=='local_service_admin'
        assert (Path.cwd()/'web/dist/index.html').is_file()
        req=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
        info=await vpn.overview(req,SimpleNamespace(username=next(iter(settings.vpn_admins))))
        assert info['profiles']==info['participants']==info['registered']==2 and info['paused']
        assert info['online'] is True and info['mode']=='private' and 'buyers' not in info
        try:await vpn.overview(req,SimpleNamespace(username=''))
        except Exception as e:assert getattr(e,'status_code',0)==403
        else:raise RuntimeError('unauthorized panel')
        return
    import main, family_api, shop
    from config import Config
    from unittest.mock import AsyncMock,patch
    cfg=Config.from_env(os.environ,dict(vpn='VPN',chatgpt='ChatGPT',claude='Claude'))
    assert main.Bot is family_api.Bot and cfg.vpn.mode=='private' and set(cfg.vpn.members)==cfg.agents
    outsider=next(i for i in range(1,4) if i not in cfg.agents)
    assert not private.active(cfg,outsider)
    with patch.object(shop,'screen',new=AsyncMock(return_value='preview')):
        result=await shop.catalog(AsyncMock(),cfg,SimpleNamespace(uid=outsider),'vpn')
        assert result=='preview'
    class NoTelegram:
        id=98765
        def __init__(self):self.actions=[]
        async def send_message(self,who,value,**kwargs):
            assert who==uid and kwargs['protect_content'] and 'vless://' in value
            assert kwargs['reply_markup'].inline_keyboard[0][0].copy_text is not None
            self.actions.append('key')
        async def send_photo(self,who,photo,**kwargs):
            assert who==uid and kwargs['protect_content'] and photo.data.startswith(b'\x89PNG')
            self.actions.append('qr')
    for uid in cfg.vpn.members:
        assert private.active(cfg,uid)
        req=await shop.catalog(None,cfg,SimpleNamespace(uid=uid),'vpn')
        assert isinstance(req,routes.Request)
        async with Client(cfg.vpn,uid) as api:
            view=private.account(cfg,await api.get('family'))
            assert all(x not in view[0] for x in ('vless://','http:','https:'))
            assert len(view[0])<1024 and ('Получить ключ','ui2:key') in view[1]
        bot=NoTelegram()
        cb=SimpleNamespace(from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(chat=SimpleNamespace(id=uid,type='private'),from_user=SimpleNamespace(id=bot.id)))
        for kind in ('key','qr'):
            cb.data='ui2:'+kind
            result=await routes.resolve(None,cfg,routes.Request(SimpleNamespace(uid=uid,edit_of=1),cb.data))
            assert isinstance(result,private.Delivery)
            assert await private.deliver(cfg,bot,cb,result) is None
            assert await private.deliver(cfg,bot,cb,private.Delivery(outsider,kind))=='Нет доступа'
        assert bot.actions==['key','qr']
asyncio.run(check())
print("verified")
"""


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise RuntimeError(label)


def paths(ref):
    require(re.fullmatch(r"[a-f0-9]{12}", ref), "revision")
    release = Path("/opt/projectvpn/releases") / ref
    candidate = PARENT / ("pvn-" + ref)
    require(
        release.resolve() == release
        and release.stat().st_uid == 0
        and (release / ".verified").is_file()
        and (release / "RELEASE.json").is_file(),
        "verified archive",
    )
    meta = json.loads((release / "RELEASE.json").read_text())
    require(meta["role"] == "yandex" and meta["revision"][:12] == ref, "role")
    return release, candidate


def copy(ref):
    os.umask(0o022)
    release, candidate = paths(ref)
    source = release / "family/app"
    require(
        os.path.ismount(JAIL)
        and LIVE.resolve() == LIVE
        and not any(
            p.is_symlink() or p.stat().st_uid or p.stat().st_mode & 0o022 for p in LIVE.rglob("*")
        ),
        "working application",
    )
    require(not (PARENT / ("before-" + ref)).exists(), "previously activated")
    if not candidate.exists():
        # Keep server-only recovery helpers and legacy assets. Never symlink to a writable home directory.
        shutil.copytree(LIVE, candidate)
        shutil.copytree(source, candidate, dirs_exist_ok=True)
    require(candidate.resolve() == candidate and candidate.stat().st_uid == 0, "candidate")
    for p in source.rglob("*"):
        dest = candidate / p.relative_to(source)
        require(
            not dest.is_symlink() and dest.stat().st_uid == 0 and not dest.stat().st_mode & 0o022,
            "candidate ownership",
        )
        if p.is_file():
            require(dest.read_bytes() == p.read_bytes(), "candidate content")
    require(
        not (candidate / ".env").exists() and not (candidate / ".env.admin").exists(),
        "no local secrets",
    )
    for p in (LIVE / "migrations").glob("*.sql"):
        require(
            p.read_bytes() == (candidate / "migrations" / p.name).read_bytes(), "old migrations"
        )
    (PARENT / "vpn-api").mkdir(exist_ok=True, mode=0o755)
    require((PARENT / "vpn-api").resolve() == PARENT / "vpn-api", "socket mountpoint")
    return candidate


def role_check(ref, role, *, live=False):
    require(role in ("bot", "panel"), "role")
    dest = LIVE if live else paths(ref)[1]
    file = "staff.env" if role == "bot" else "timezone.env"
    key = "vpn.internal" if role == "bot" else "vpn.admin"
    settings = [
        "User=svc_" + role,
        "Group=svc_" + role,
        "RootDirectory=/srv/family/root",
        "MountAPIVFS=yes",
        "WorkingDirectory=/" + str(dest.relative_to(JAIL)),
        "BindReadOnlyPaths=/run/family-vpn-api:/opt/family/vpn-api",
        "LoadCredential=" + key + ":/etc/projectvpn/" + key,
        "LoadCredential=vpn.members:/etc/projectvpn/vpn.members",
        "EnvironmentFile=/etc/family/" + file,
        "EnvironmentFile=/etc/projectvpn/family-" + role + ".env",
        "Environment=FAMILY_VPN_TRANSPORT=unix",
        "Environment=FAMILY_CHECK_ROLE=" + role,
        "Environment=CUSTOMER_MESSAGES_ENABLED=false",
        "Environment=CAPACITY_NOTIFICATIONS_ENABLED=false",
        "Environment=LANG=C.UTF-8",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "MemoryMax=230M",
        "TasksMax=36",
        "LimitCORE=0",
        "UMask=0077",
    ]
    if role == "panel":
        settings += [
            "Environment=ADMIN_ORIGIN=http://127.0.0.1:8765",
            "Environment=ADMIN_DATABASE_URL=postgresql:///service_bot?host=/var/lib/family/socket",
        ]
    args = ["systemd-run", "--quiet", "--pipe", "--collect", "--wait"]
    for s in settings:
        args += ["-p", s]
    result = subprocess.run(
        [*args, "/opt/family/venv/bin/python", "-IB", "-"],
        input=PROBE,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode or result.stdout.strip() != "verified":
        print(
            role,
            "check",
            result.returncode,
            re.findall(r'File "<stdin>", line (\d+)', result.stderr)[-3:],
            [
                s
                for s in (
                    "AssertionError",
                    "ValueError",
                    "RuntimeError",
                    "Permission denied",
                    "PermissionError",
                    "HTTPException",
                    "TimeoutError",
                    "KeyError",
                    "Unavailable",
                    "Invalid",
                    "AttributeError",
                    "ModuleNotFoundError",
                    "TypeError",
                    "ImportError",
                    "NameError",
                    "No such file",
                    "credential",
                    "role",
                    "authentication",
                    "Failed",
                )
                if s in result.stderr
            ],
            flush=True,
        )
        raise RuntimeError("role probe")
    print(role, "actual credentials + socket, no outbound Telegram: OK", flush=True)


def prepare(ref):
    require(os.getuid() == 0, "root")
    candidate = copy(ref)
    require(len(list((candidate / "migrations").glob("*.sql"))) == 30, "migration list")
    for item in ("bot", "panel"):
        role_check(ref, item)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    prepare(parser.parse_args().revision)
