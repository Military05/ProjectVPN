#!/usr/bin/python3 -I
import time,json,os,re,subprocess,sys
from pathlib import Path
os.umask(0o077)
state=Path('/var/lib/family_store/health/reachability.json')
s=json.loads(state.read_text()) if state.exists() else {}
now=time.time()
try:
    r=subprocess.run(['/usr/bin/curl','-q','--max-time','8','--noproxy','*','-so','/dev/null','-w','%{http_code}','https://153.51.173.244:9443/'],timeout=10,capture_output=True)
    ok=r.returncode==0 and r.stdout==b'404'
except Exception:ok=False
s['checked']=now
if ok:
    if s.get('misses',0)>=3:
        s['last_incident']={'first_failure':s.get('first_failure'),'first_success':now}
        print('Yandex endpoint reachable again')
    s.update(misses=0,success=now)
else:
    if not s.get('misses'):s['first_failure']=now
    s['misses']=s.get('misses',0)+1
    if s['misses']==3:print('Yandex HTTPS endpoint unreachable')
tmp=state.with_suffix('.new');tmp.write_text(json.dumps(s));os.replace(tmp,state)
for f in Path('/var/lib/family_store/inbox').glob('*.fam'):
    if re.fullmatch(r'\d{8}T\d{6}Z\.fam',f.name) and f.is_file() and not f.is_symlink() and now-f.stat().st_mtime>30*86400:
        f.unlink()
sys.exit(1 if s['misses']>=3 else 0)
