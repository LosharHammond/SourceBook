"""Persist scheduled-run health without storing logs or secrets."""
import json
import sys
import time
from .db import DB


def record(db, kind, status):
    if kind not in ('worldwide','requested') or status not in ('running','success','failure','cancelled','waiting_source'):
        raise ValueError('Invalid pipeline state')
    key='pipeline_'+kind
    row=json.loads(db.meta(key,'{}'))
    now=time.time()
    row.update(kind=kind,status=status,updated_at=now)
    if status=='running': row['started_at']=now
    else: row['finished_at']=now
    if status=='success': row['last_success_at']=now
    db.set_meta(key,json.dumps(row))
    return row


def health(db):
    rows=[]
    for kind,limit in [('worldwide',7200),('requested',3600)]:
        row=json.loads(db.meta('pipeline_'+kind,'{}'))
        row.setdefault('kind',kind)
        row.setdefault('status','not_reported')
        row['stale']=time.time()-row.get('last_success_at',0)>limit
        rows.append(row)
    return rows


if __name__=='__main__':
    record(DB(),sys.argv[1],sys.argv[2])
