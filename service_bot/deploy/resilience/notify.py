"""Send only predefined health reports to the first private Family administrator."""
import http.client,json,ssl,socket,sys,os
from pathlib import Path

HOST = "api.telegram.org"
def main():
    os.umask(0o077)
    probe=sys.argv[1:]==['--check']
    if not probe and len(sys.argv)!=1:return 1
    config=Path('/etc/family')
    staff=dict(row.split('=',1) for row in (config/'staff.env').read_text().splitlines() if '=' in row)
    uid=int(staff['STAFF_IDS'].split(',')[0])
    if uid<=0 or uid not in [int(i) for i in staff['BILLING_STAFF_IDS'].split(',')]:return 1
    if not probe and (config/'maintenance').exists():return 1
    body={'chat_id':uid}
    if not probe:
        message=sys.stdin.read(1501).strip()
        if len(message)>1500 or not message.startswith(('🟢 Сервер восстановлен','🟢 Проверки снова проходят','🔴 Сервер требует внимания')):return 1
        body['text']=message
    token=(config/'telegram.token').read_text().strip()
    conn=http.client.HTTPSConnection(HOST,timeout=6,context=ssl.create_default_context())
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(7)
        sock.connect('/run/family-api/telegram.sock')
        conn.sock=ssl.create_default_context().wrap_socket(sock,server_hostname=HOST)
        try:
            method='getChat' if probe else 'sendMessage'
            conn.request('POST','/bot'+token+'/'+method,body=json.dumps(body).encode(),headers={'Content-Type':'application/json','Connection':'close'})
            resp=conn.getresponse()
            parsed=json.loads(resp.read(1048576))
            if resp.status==200 and parsed.get('ok') is True:
                result=parsed['result'] if probe else parsed['result']['chat']
                if result['type']=='private' and result['id']==uid:
                    if probe: print('Private recipient verified, no message sent')
                    return 0
            if 400<=resp.status<500 and parsed.get('ok') is False:return 1
            return 2
        except Exception:return 2
        finally:conn.close()
if __name__=="__main__":
    try:sys.exit(main())
    except Exception:sys.exit(1)
