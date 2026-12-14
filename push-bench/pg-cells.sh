#!/usr/bin/env bash
set -euo pipefail
: "${out:?}"
python3 -IB - <<'CHECK' >"$out/pg.tsv"
import sys,os
sys.path.insert(0,'scripts')
from fixture_postgres import Postgres,owned_postgres
url=os.environ['GITSERV_TEST_DATABASE_URL']
pg=Postgres(url)
owned_postgres(pg,url)
code,row=pg.query("""SELECT current_setting('server_version_num'),current_setting('plan_cache_mode'),
 current_setting('jit'),pg_jit_available(),current_setting('jit_above_cost'),
 current_setting('jit_inline_above_cost'),current_setting('jit_optimize_above_cost'),
 current_setting('fsync'),current_setting('synchronous_commit'),current_setting('full_page_writes')""",timeout=10)
assert code==0
code,provider=pg.query("SET jit=on", "SELECT pg_jit_available()",timeout=10)
assert code==0 and provider.strip()=='t','PostgreSQL JIT provider unavailable in dedicated connection'
row=row.strip()+'|provider='+provider.strip()
assert row=='190000|auto|off|f|100000|500000|500000|on|on|on|provider=t', 'PG19 JIT, planner or durability profile mismatch'
print(row.strip())
CHECK
cat "$out/pg.tsv"
exec "$@"
