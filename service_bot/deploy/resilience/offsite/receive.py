#!/usr/bin/python3 -I
"""Only receive sealed Family snapshots from the designated machine."""
import fcntl,hashlib,os,sys,signal,time,re,tempfile,shutil
from pathlib import Path
from datetime import datetime,timezone
def receive():
    os.umask(0o077)
    signal.alarm(150)
    if sys.argv[1:]!=['-c','family-store'] or os.environ.get('SSH_ORIGINAL_COMMAND')!='put':return 1
    base=Path('/var/lib/family_store/inbox')
    lock=(base/'.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    for tmp in base.glob('.tmp-*'):
        if time.time()-tmp.stat().st_mtime>900:tmp.unlink()
    raw=sys.stdin.buffer.readline(160)
    m=re.fullmatch(rb'(\d{8}T\d{6}Z) ([a-f0-9]{64}) ([0-9]{1,9})\n',raw)
    if not m:return 1
    ts=m[1].decode()
    date=datetime.strptime(ts,'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).timestamp()
    size=int(m[3]);digest=m[2].decode()
    if not (-300<=time.time()-date<=86400*3 and 256<size<=128*1024**2):return 1
    if shutil.disk_usage(base).free<2*1024**3:return 1
    final=base/(ts+'.fam')
    backups=sorted(p for p in base.glob('*.fam') if re.fullmatch(r'\d{8}T\d{6}Z\.fam',p.name) and p.is_file() and not p.is_symlink())
    if final in backups or sum(p.name[:8]==ts[:8] for p in backups)>=4:return 1
    if sum(p.stat().st_size for p in backups)+size>2*1024**3:return 1
    with tempfile.NamedTemporaryFile(dir=base,prefix='.tmp-',delete=False) as f:
        fpath=Path(f.name)
        try:
            left=size
            h=hashlib.sha256()
            while left:
                b=sys.stdin.buffer.read(min(65536,left))
                if not b or (left==size and not b.startswith(b'FAMOFF01')):return 1
                f.write(b);h.update(b);left-=len(b)
            if h.hexdigest()!=digest:return 1
            f.flush();os.fsync(f.fileno())
            with fpath.open('rb') as check:
                if hashlib.file_digest(check,'sha256').hexdigest()!=digest:return 1
            os.link(fpath,final)
        finally:fpath.unlink(missing_ok=True)
    fd=os.open(base,os.O_DIRECTORY|os.O_RDONLY);os.fsync(fd);os.close(fd)
    print(digest,flush=True)
    return 0
if __name__=='__main__':
    try:sys.exit(receive())
    except Exception:sys.exit(1)
