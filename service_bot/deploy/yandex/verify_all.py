import os,sys,json,psycopg
from pathlib import Path
from extra import extra
from audit import manifest,check_migrations
meta=json.load(sys.stdin)
with psycopg.connect(os.environ["MIGRATION_DATABASE_URL"]) as db:
 db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
 check_migrations(db,Path.cwd())
 result=manifest(db)
 if result!=meta['tables']:
  print('Mismatches:',[k for k in set(result)|set(meta['tables']) if result.get(k)!=meta['tables'].get(k)])
  sys.exit(1)
 print('Matched: tables',len(result),'rows',sum(t[0] for t in result.values()))
 current=extra(db)
 for k in ['finance','sequences','acl']:
  if current[k]!=meta['extra'][k]:sys.exit(k+' mismatch')
  print(k,'OK')
 print('roles',db.execute("""SELECT has_table_privilege('svc_bot','monthly_statement_targets','SELECT'),has_table_privilege('svc_panel','billing_series','SELECT'),NOT has_table_privilege('svc_bot','finance_entries','SELECT'),NOT has_table_privilege('svc_panel','outbox','SELECT')""").fetchone())
 print('Open/failed deliveries',db.execute("SELECT count(*) FILTER (WHERE failed IS NULL AND sent_id IS NULL AND retired_sent_id IS NULL),count(*) FILTER (WHERE failed IS NOT NULL) FROM outbox").fetchone())
 print('news queue',db.execute("select count(*) from news_posts where state in ('sending','uncertain','queued')").fetchone()[0])
