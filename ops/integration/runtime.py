"""Install Ubuntu binaries in a private prefix. No apt install, cluster activation or shared config."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

BASE = Path("/opt/projectvpn")
BIN = BASE / "runtime"
LIB = "usr/lib/x86_64-linux-gnu"
PACKAGES = (
    "libatomic1",
    "libjemalloc2",
    "liblzf1",
    "redis-tools",
    "redis-server",
    "libpq5",
    "postgresql-client-16",
    "postgresql-16",
)


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise RuntimeError(label)


def run(*argv, cwd=None, lib=None, timeout=90):
    env = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "LC_ALL": "C",
        "DEBIAN_FRONTEND": "noninteractive",
    }
    if lib:
        env["LD_LIBRARY_PATH"] = str(lib)
    result = subprocess.run(
        argv, capture_output=True, check=False, cwd=cwd, env=env, text=True, timeout=timeout
    )
    if result.returncode:
        print(
            "error",
            Path(argv[0]).name,
            result.returncode,
            [
                k
                for k in (
                    "404",
                    "not found",
                    "Unable to fetch",
                    "not authenticated",
                    "Permission denied",
                    "not available",
                    "resolve",
                    "Hash Sum mismatch",
                    "Could not connect",
                    "shared libraries",
                )
                if k in result.stderr
            ],
            flush=True,
        )
    require(not result.returncode, "command")
    return result.stdout.strip()


def install():
    require(
        os.geteuid() == 0
        and os.uname().machine == "x86_64"
        and 'VERSION_ID="24.04"' in Path("/etc/os-release").read_text(),
        "platform",
    )
    os.umask(0o022)
    BASE.mkdir(mode=0o755, exist_ok=True)
    require(
        BASE.resolve() == BASE and BASE.stat().st_uid == 0 and not BASE.stat().st_mode & 0o022,
        "prefix",
    )
    if not BIN.exists():
        with tempfile.TemporaryDirectory(prefix=".prepare-", dir=BASE) as td:
            folder = Path(td)
            deb = folder / "packages"
            runtime = folder / "runtime"
            deb.mkdir()
            runtime.mkdir()
            # _apt only needs write access to this temporary download directory.
            folder.chmod(0o711)
            shutil.chown(deb, user="_apt")
            run(
                "apt-get",
                "-o",
                "Acquire::Retries=1",
                "-o",
                "Acquire::http::Timeout=15",
                "-o",
                "APT::Get::AllowUnauthenticated=false",
                "download",
                *PACKAGES,
                cwd=deb,
                timeout=160,
            )
            records = {}
            for pkg in sorted(deb.glob("*.deb")):
                name = run("dpkg-deb", "-f", pkg, "Package")
                version = run("dpkg-deb", "-f", pkg, "Version")
                require(name in PACKAGES and name not in records, "distribution")
                sha = hashlib.sha256(pkg.read_bytes()).hexdigest()
                require(
                    "SHA256: " + sha in run("apt-cache", "show", name + "=" + version).splitlines(),
                    "apt digest",
                )
                run("dpkg-deb", "--extract", pkg, runtime)
                records[name] = {"version": version, "sha256": sha}
            require(records.keys() == set(PACKAGES), "package list")
            # Refuse any executable linked outside the unpacked installation via an absolute symlink.
            for binary in (
                "usr/lib/postgresql/16/bin/postgres",
                "usr/lib/postgresql/16/bin/initdb",
                "usr/lib/postgresql/16/bin/psql",
                "usr/bin/redis-server",
                "usr/bin/redis-cli",
            ):
                target = runtime / binary
                require(target.resolve().is_relative_to(runtime), "binary link")
                require(
                    "not found" not in run("ldd", target, lib=runtime / LIB), "shared libraries"
                )
            (runtime / "packages.json").write_text(json.dumps(records, indent=2) + "\n")
            runtime.rename(BIN)
    require(BIN.resolve() == BIN and (BIN / "packages.json").is_file(), "invalid installation")
    for binary in ("usr/lib/postgresql/16/bin/postgres", "usr/bin/redis-server"):
        print(run(BIN / binary, "--version", lib=BIN / LIB)[:82], flush=True)


if __name__ == "__main__":
    install()
