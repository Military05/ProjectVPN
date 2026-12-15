import json,sys,os,re,subprocess,hashlib,time,fcntl,shutil
from pathlib import Path
from datetime import datetime,timezone
BASE=Path('/srv/family/root/var/backups/family')
STATE=Path('/var/lib/family-ops/offsite.json')
SSH=['/usr/bin/ssh','-F','/dev/null','-o','StrictHostKeyChecking=yes','-o','BatchMode=yes','-o','ForwardAgent=no','-o','IdentityAgent=none','-o','IdentitiesOnly=yes','-o','ConnectTimeout=10','-o','ClearAllForwardings=yes','-o','UpdateHostKeys=no','-o','UserKnownHostsFile=/etc/family/nl_known_hosts','-o','GlobalKnownHostsFile=/dev/null','-i','/etc/family/store_key','family_store@5.181.134.207','put']
def send():
    os.umask(0o077)
    lock=STATE.with_suffix('.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    files=sorted(p for p in BASE.glob('service-*.dump') if re.fullmatch(r'service-\d{8}T\d{6}Z\.dump',p.name) and not p.is_symlink() and p.is_file())
    latest=files[-1]
    if STATE.exists() and json.loads(STATE.read_text()).get('name')==latest.name:return
    if time.time()-latest.stat().st_mtime>30*3600:raise ValueError
    data=subprocess.run(['/usr/bin/python3','-IB',str(Path(__file__).with_name('seal.py'))],stdout=subprocess.PIPE,check=True,timeout=120).stdout
    if not data.startswith(b'FAMOFF01'):raise ValueError
    digest=hashlib.sha256(data).hexdigest()
    ts=latest.name[8:24]
    assert re.fullmatch('[0-9]{8}T[0-9]{6}Z',ts)
    head=f'{ts} {digest} {len(data)}\n'.encode()
    result=subprocess.run(SSH,input=head+data,capture_output=True,timeout=150,check=True)
    if result.stdout.strip()!=digest.encode():raise ValueError
    tmp=STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(name=latest.name,encrypted_size=len(data),sha256=digest,at=time.time())))
    os.replace(tmp,STATE)
    print('Offsite encrypted receipt verified')
if __name__=='__main__':
    try:send()
    except Exception as e:sys.exit('Offsite failure: '+type(e).__name__)
