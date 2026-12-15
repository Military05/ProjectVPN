from psycopg import sql
import hashlib
def extra(db):
    seq={}
    for n, in db.execute("select sequencename from pg_sequences where schemaname='public' order by 1"):
        seq[n]=list(db.execute(sql.SQL('select last_value,is_called from public.{}').format(sql.Identifier(n))).fetchone())
    rights=db.execute("""SELECT grantee,table_name,column_name,privilege_type FROM information_schema.column_privileges WHERE table_schema='public' AND grantee IN ('svc_panel','svc_bot') ORDER BY 1,2,3,4""").fetchall()
    fn=db.execute("""select p.oid::regprocedure::text,has_function_privilege('svc_bot',p.oid,'execute'),has_function_privilege('svc_panel',p.oid,'execute') from pg_proc p join pg_namespace n on p.pronamespace=n.oid where n.nspname='public' order by 1""").fetchall()
    totals=db.execute("select kind,count(*),sum(amount_minor) from finance_entries group by kind order by 1").fetchall()
    return {'sequences':seq,'acl':hashlib.sha256(repr((rights,fn)).encode()).hexdigest(),'finance':hashlib.sha256(repr(totals).encode()).hexdigest()}

