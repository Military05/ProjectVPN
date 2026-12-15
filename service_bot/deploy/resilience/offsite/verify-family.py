"""Проверка внешнего архива на Mac без распаковки на диск."""
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile

LIMIT = 128 * 1024**2

def check(ok):
    if not ok:
        raise ValueError("Не прошла проверка архива")

def verify(src):
    check(src.is_file() and not src.is_symlink() and 100 < src.stat().st_size <= LIMIT)
    tool = Path(__file__).resolve().parent / "family-offsite"
    with src.open("rb") as f:
        data = subprocess.run([str(tool), "open"], stdin=f, stdout=subprocess.PIPE,
                              check=True, timeout=120).stdout
    hashes, dump, _ = verified_dump(data)
    print("Расшифровка и контрольные суммы проверены. Файлов:",len(hashes))
    print("Дамп",PurePosixPath(dump).name,"SHA-256",hashes[dump])


def verified_dump(data):
    """Return only the validated dump and hash index, without extracting files."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as doc:
        paths = {}
        total = 0
        for member in doc:
            name = member.name
            total += member.size
            check(member.isfile() and 0 <= member.size and total <= LIMIT and len(paths)<4096)
            check(re.fullmatch(r"[a-zA-Z0-9_@/+.\-]+", name) is not None)
            path = PurePosixPath(name)
            check(not path.is_absolute() and ".." not in path.parts and str(path) == name)
            check(name not in paths)
            paths[name] = member
        manifest = doc.extractfile(paths.pop("SHA256SUMS")).read().decode("ascii")
        hashes = {}
        for line in manifest.splitlines():
            h, name = line.split("  ", 1)
            check(name not in hashes and name in paths)
            hashes[name] = h
            check(hashlib.sha256(doc.extractfile(paths[name]).read()).hexdigest() == h)
        check(paths.keys() == hashes.keys())
        check({"etc/family/staff.env", "etc/family/timezone.env",
               "opt/family/app/main.py", "etc/systemd/system/family-db.service"} <= paths.keys())
        dumps = [p for p in paths if re.fullmatch(r"var/backups/family/service-\d{8}T\d{6}Z\.dump", p)]
        check(len(dumps) == 1)
        dump = doc.extractfile(paths[dumps[0]]).read()
        check(dump.startswith(b"PGDMP"))
        return hashes, dumps[0], dump

if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Укажите один файл .fam")
    try:
        verify(Path(sys.argv[1]))
    except Exception as exc:
        sys.exit("Ошибка проверки копии ("+type(exc).__name__+"). Не используйте её до сверки.")

