"""Read-only production query timings; never print connection strings or row contents."""
import json
import os
import time
import psycopg

started = time.perf_counter()
with psycopg.connect(os.environ['DATABASE_URL'], connect_timeout=15, prepare_threshold=None) as conn:
    print(json.dumps({'connect_seconds': round(time.perf_counter()-started, 3)}), flush=True)
    conn.execute('SET TRANSACTION READ ONLY')
    conn.execute('SET LOCAL search_path TO sourcebook, public')
    conn.execute("SET LOCAL statement_timeout = '15s'")
    queries = {
        'inventory': "SELECT count(*) AS businesses, count(*) FILTER (WHERE dataset LIKE 'registered-businesses-%') AS registry_only, count(*) FILTER (WHERE website <> '') AS websites FROM entities WHERE hidden=0",
        'source_mix': "SELECT COALESCE(nullif(extra,''),'{}')::jsonb->>'src' AS source,count(*) FROM entities WHERE hidden=0 GROUP BY 1",
        'indexes': "SELECT tablename,indexname FROM pg_indexes WHERE schemaname='sourcebook' ORDER BY tablename,indexname",
        'home_counts': "EXPLAIN (ANALYZE, FORMAT JSON) SELECT d.slug,(SELECT count(*) FROM entities e WHERE e.dataset=d.slug AND e.hidden=0) AS n FROM datasets d WHERE d.status IN ('published','discovered')",
        'search_facets': "EXPLAIN (ANALYZE, FORMAT JSON) SELECT d.country,count(*) FROM search s JOIN entities e ON e.id=s.entity JOIN datasets d ON d.slug=s.dataset WHERE s.doc @@ to_tsquery('simple','restaurant:* | cafe:* | food:*') AND e.hidden=0 AND d.status IN ('published','discovered') GROUP BY d.country",
    }
    for name, query in queries.items():
        t = time.perf_counter(); rows = conn.execute(query).fetchall()
        data = rows
        if name in ('home_counts','search_facets'):
            plan=rows[0][0][0]; data={k:plan[k] for k in ('Planning Time','Execution Time')}
        print(json.dumps({'query':name,'seconds':round(time.perf_counter()-t,3),'result':data}, default=str),flush=True)
