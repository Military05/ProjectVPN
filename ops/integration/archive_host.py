"""Prepare the dedicated ProjectVPN archive host and its encrypted SSH transport."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import pwd
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from yandex_data import account

HOME = Path("/var/lib/projectvpn-archive")
TOOLS = Path("/opt/projectvpn/archive-tools")
ENVELOPE = Path("/etc/projectvpn/archive.env")
STORE_ACCOUNT = "pvnarchive"
SOURCE_ACCOUNT = "pvnbackup"
VOLUME_LIMIT = "8G"
GIB = 1024**3


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def run(args, *, user=None, env=None, timeout=60):
    if user:
        args = ["/usr/sbin/runuser", "-u", user, "--", "/usr/bin/env", "-i",
                *(f"{k}={v}" for k, v in (env or {}).items()), *args]
    p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if p.returncode:
        # Never pass Borg environment, addresses, execution details or keys to logs.
        flags = [code for code in ("does not exist", "Connection refused", "timed out",
                                   "Permission denied", "Host key verification failed",
                                   "quota", "Invalid", "Passphrase", "already exists")
                 if code in p.stderr.decode(errors="replace")]
        print("Archive step failed", Path(args[-1] if len(args) == 1 else args[0]).name,
              p.returncode, flags, file=sys.stderr)
        raise RuntimeError("archive_command")
    return p.stdout


def folder(path, owner=0, group=0, mode=0o700):
    if not path.exists():
        path.mkdir(mode=mode)
        os.chown(path, owner, group)
        path.chmod(mode)
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISDIR(info.st_mode) and info.st_uid == owner
         and info.st_gid == group and stat.S_IMODE(info.st_mode) == mode, "archive_directory")


def write(path, data, *, owner=0, group=0, mode=0o600):
    if not path.exists() and not path.is_symlink():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            try:
                os.fchmod(out.fileno(), mode)
                os.fchown(out.fileno(), owner, group)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
                os.link(temporary, path, follow_symlinks=False)
            finally:
                temporary.unlink(missing_ok=True)
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_uid == owner
         and info.st_gid == group and stat.S_IMODE(info.st_mode) == mode
         and path.read_bytes() == data, "archive_file_mismatch")


def host(value):
    addr = ipaddress.IPv4Address(value)
    need(addr.is_global, "expected_public_ipv4")
    return str(addr)


def public_key(value):
    need(re.fullmatch(r"ssh-ed25519 [0-9A-Za-z+/]{68}", value), "unexpected_ssh_key")
    return value


def validate_borg():
    need(run(["/usr/bin/borg", "--version"]).startswith(b"borg 1.2."), "borg_version")


def source(details):
    validate_borg()
    need(shutil.disk_usage(HOME.parent).free >= 16 * GIB, "insufficient_source_space")
    target = host(details["destination"])
    pinned_key = public_key(details["hostkey"])
    revision = details["revision"]
    need(re.fullmatch(r"[a-f0-9]{40}", revision), "archive_release")
    info = account(SOURCE_ACCOUNT)
    own = {"owner": info.pw_uid, "group": info.pw_gid}
    folder(HOME, **own)
    state = HOME / "transport"
    folder(state, **own)
    identity = state / "id_ed25519"
    pubfile = identity.with_suffix(".pub")
    need(identity.exists() == pubfile.exists(), "incomplete_transport_key")
    if not identity.exists():
        run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ProjectVPN-archive",
             "-f", str(identity)], user=SOURCE_ACCOUNT)
    for path in (identity, pubfile):
        st = path.lstat()
        need(path.resolve() == path and stat.S_ISREG(st.st_mode) and st.st_uid == info.pw_uid
             and not st.st_mode & 0o022 and st.st_size < 4096, "archive_identity")
    need(not identity.stat().st_mode & 0o077, "private_identity")
    write(state / "known_hosts", f"{target} {pinned_key}\n".encode(), **own)
    password = state / "passphrase"
    if not password.exists():
        write(password, (secrets.token_urlsafe(48) + "\n").encode(), **own)
    need(password.resolve() == password and password.is_file()
         and password.stat().st_uid == info.pw_uid and not password.stat().st_mode & 0o077
         and re.fullmatch(rb"[A-Za-z0-9_-]{64}\n", password.read_bytes()), "archive_passphrase")
    old_rsh = (
        "/usr/bin/ssh -F /dev/null -a -x -o BatchMode=yes -o StrictHostKeyChecking=yes "
        "-o UpdateHostKeys=no -o ConnectTimeout=12 -o ServerAliveInterval=20 "
        "-o ServerAliveCountMax=3 -o ForwardAgent=no -o ClearAllForwardings=yes "
        "-o GlobalKnownHostsFile=/dev/null -o IdentityAgent=none -o IdentitiesOnly=yes "
        f"-o UserKnownHostsFile={state / 'known_hosts'} -i {identity}"
    )
    rsh = old_rsh.replace(
        "/usr/bin/ssh ",
        "/usr/bin/ssh -o ControlMaster=auto -o ControlPersist=90 -o ConnectionAttempts=3 "
        f"-o ControlPath={state / 'borg-ssh'} ",
        1,
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LD_LIBRARY_PATH": "/opt/projectvpn/runtime/usr/lib/x86_64-linux-gnu",
        "PGHOST": "/run/projectvpn-db",
        "PGDATABASE": "projectvpn",
        "PGUSER": SOURCE_ACCOUNT,
        "VPN_PG_BIN": "/opt/projectvpn/runtime/usr/lib/postgresql/16/bin",
        "VPN_VAULT": str(HOME / "vault"),
        "VPN_RELEASE": revision,
        "BORG_BASE_DIR": str(HOME / "borg"),
        "BORG_REPO": f"ssh://{STORE_ACCOUNT}@{target}{HOME / 'store'}",
        "BORG_RSH": rsh,
        "BORG_PASSCOMMAND": f"/bin/cat {password}",
    }
    if ENVELOPE.exists():
        previous = source_env()
        if previous == {**env, "BORG_RSH": old_rsh}:
            upgrade = ENVELOPE.with_name(".archive.env.multiplex")
            write(upgrade, environment_bytes(env))
            os.replace(upgrade, ENVELOPE)
    write(ENVELOPE, environment_bytes(env))
    pub = pubfile.read_text().split()[:2]
    return {"public_key": public_key(" ".join(pub))}


def environment_bytes(env):
    return "".join(f'{key}="{value}"\n' for key, value in env.items()).encode()


def store(details):
    validate_borg()
    need(shutil.disk_usage(HOME.parent).free >= 16 * GIB, "insufficient_archive_space")
    source_host = host(details["source"])
    key = public_key(details["public_key"])
    folder(HOME, mode=0o755)
    try:
        info = pwd.getpwnam(STORE_ACCOUNT)
    except KeyError:
        run(["/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
             "--home-dir", str(HOME), "--shell", "/bin/sh", "--comment",
             "ProjectVPN offsite Borg archive", STORE_ACCOUNT])
        info = pwd.getpwnam(STORE_ACCOUNT)
    need(0 < info.pw_uid < 1000 and info.pw_dir == str(HOME) and info.pw_shell == "/bin/sh"
         and info.pw_gecos == "ProjectVPN offsite Borg archive", "archive_account_collision")
    folder(HOME / "store", info.pw_uid, info.pw_gid)
    folder(HOME / ".ssh", mode=0o755)
    restricted = (
        f'from="{source_host}",restrict,'
        f'command="/usr/bin/borg serve --append-only --storage-quota {VOLUME_LIMIT} '
        f'--restrict-to-repository {HOME / "store"}" {key} ProjectVPN-archive\n'
    )
    write(HOME / ".ssh" / "authorized_keys", restricted.encode(), mode=0o644)
    return {"store_prepared": True, "empty": not any((HOME / "store").iterdir())}


def source_env():
    info = ENVELOPE.lstat()
    need(ENVELOPE.resolve() == ENVELOPE and stat.S_ISREG(info.st_mode)
         and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600, "archive_environment")
    return dict(word.split("=", 1) for word in shlex.split(ENVELOPE.read_text(), comments=True))


def borg_source(action):
    validate_borg()
    env = source_env()
    args = ["/usr/bin/borg"]
    if action in ("repository", "initialize-repository"):
        # A failed info alone is not a reason to run init against an existing repository.
        verification = subprocess.run(
            ["/usr/sbin/runuser", "-u", SOURCE_ACCOUNT, "--", "/usr/bin/env", "-i",
             *(f"{k}={v}" for k, v in env.items()), *args, "info", "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
        if verification.returncode:
            err = verification.stderr.lower()
            need(action == "initialize-repository" and any(reason in err for reason in (
                b"does not exist", b"no repository found", b"is not a valid repository"
            )), "borg_repository_unavailable")
            run([*args, "init", "--encryption=repokey-blake2", "--append-only"], user=SOURCE_ACCOUNT, env=env)
        info = json.loads(run([*args, "info", "--json"], user=SOURCE_ACCOUNT, env=env))
        need(info["encryption"]["mode"] == "repokey-blake2", "unexpected_borg_encryption")
        return {"encrypted_repository": True}
    key = run([*args, "key", "export", env["BORG_REPO"], "-"], user=SOURCE_ACCOUNT, env=env)
    need(key.startswith(b"BORG_KEY ") and len(key) < 32768, "invalid_archive_key")
    password = (HOME / "transport/passphrase").read_text().strip()
    return {"format": "ProjectVPN-Borg-1", "repository": env["BORG_REPO"], "key": key.decode(),
            "passphrase": password}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("source", "store", "repository", "initialize-repository", "escrow"))
    action = parser.parse_args().action
    need(os.geteuid() == 0, "root_required")
    os.umask(0o077)
    if action in ("source", "store"):
        details = json.loads(sys.stdin.buffer.read(8192))
        info = source(details) if action == "source" else store(details)
    else:
        info = borg_source(action)
    print(json.dumps(info))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Archive setup failed: " + type(exc).__name__)
