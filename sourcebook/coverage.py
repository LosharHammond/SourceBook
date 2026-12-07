"""Balanced country/sector coverage, with explicit source and storage shortages."""
from __future__ import annotations
import json
import hashlib
import re
import time

# Specific services precede their broader families. One place occupies one coverage slot.
SECTORS = [
 ('pharmacies','Pharmacies',r'pharmac|drugstore'),
 ('dentists','Dentists',r'dentist|dental'),
 ('veterinary','Veterinary clinics',r'veterinar|animal.hospital'),
 ('clinics','Hospitals and clinics',r'hospital|clinic|medical|doctor|physician|healthcare'),
 ('banks','Banks and credit unions',r'bank|credit.union'),
 ('insurance','Insurance',r'insurance'),
 ('accountants','Accountants',r'accountan|bookkeep|tax.service'),
 ('lawyers','Lawyers',r'lawyer|legal.service|attorney'),
 ('real-estate','Real estate',r'real.estate|estate.agent'),
 ('software','Software and IT',r'software|web.design|web.develop|information.technology|computer.service|it.service'),
 ('logistics','Logistics and freight',r'logistic|freight|shipping|courier|delivery.service|cargo'),
 ('travel','Travel agencies',r'travel.agenc|tour.operator'),
 ('hotels','Hotels and accommodation',r'hotel|motel|hostel|guest.house|lodging|accommodation|bed.and.breakfast'),
 ('cafes','Cafes',r'cafe|coffee.shop|tea.house'),
 ('bakeries','Bakeries',r'bakery|bakeries|baked.goods'),
 ('restaurants','Restaurants',r'restaurant|diner|fast.food|food.court'),
 ('groceries','Groceries and supermarkets',r'grocery|supermarket|convenience.store|food.market'),
 ('butchers','Butchers and seafood',r'butcher|meat.shop|seafood.market|fish.market'),
 ('fuel','Fuel stations',r'gas.station|fuel|petrol|service.station'),
 ('car-repair','Car repair',r'auto.repair|car.repair|automotive.repair|tire|vehicle.repair'),
 ('vehicles','Vehicle sales and transport',r'car.dealer|auto.dealer|vehicle|taxi|transport|car.rental'),
 ('salons','Hair and beauty',r'hair|barber|salon|beauty|cosmetic|spa'),
 ('gyms','Gyms and fitness',r'fitness|gym|yoga|sport.club'),
 ('driving-schools','Driving schools',r'driving.school'),
 ('schools','Schools and education',r'school|college|university|education|tutor'),
 ('clothing','Clothing and textiles',r'clothing|clothes|apparel|fashion|textile|tailor|shoe|footwear'),
 ('electronics','Electronics and mobile phones',r'electronic|mobile.phone|cell.phone|computer.store'),
 ('furniture','Furniture',r'furniture|carpenter|home.furnishing'),
 ('hardware','Hardware and building supplies',r'hardware|building.supp|building.material|lumber|do.it.yourself'),
 ('construction','Construction and trades',r'construction|contractor|plumb|electrician|roof|building.service'),
 ('agriculture','Agriculture',r'agricultur|farm|agrarian|seed|fertili|agro'),
 ('manufacturing','Manufacturing',r'manufactur|factor|industrial|works|food.process|food.manuf|beverage.produc|bottling|rice.mill|cocoa.process|palm.oil'),
 ('printing','Printing',r'print|copy.shop|sign.mak'),
 ('wholesale','Wholesale and distribution',r'wholesale|distribut|import.export'),
 ('cleaning','Cleaning and laundry',r'cleaning|laundry|dry.clean'),
 ('renewables','Solar and renewable energy',r'solar|renewable|wind.power'),
 ('marketing','Marketing and media',r'marketing|advertis|public.relation|media|design.agenc'),
 ('professional','Professional services',r'consult|business.service|financial.service|engineering|architect'),
 ('leisure','Entertainment and leisure',r'entertain|cinema|theater|theatre|museum|recreation|amusement'),
 ('other','Other shops and services',r'.*'),
]
PATTERNS=[(key,re.compile(pattern,re.I)) for key,_,pattern in SECTORS]

def sector_for(category):
    return next(key for key,rx in PATTERNS if rx.search(category or ''))

def sector_sql(expression):
    # Patterns are maintained here, never interpolated from user input.
    return 'CASE '+ ' '.join("WHEN regexp_matches(lower("+expression+"), '"+pattern+"') THEN '"+key+"'" for key,_,pattern in SECTORS[:-1])+" ELSE 'other' END"

def counts(db):
    with db.conn() as c:
        rows=c.execute("SELECT d.country,e.products,COUNT(*) FROM entities e JOIN datasets d ON d.slug=e.dataset WHERE e.hidden=0 AND e.demo=0 AND e.dataset LIKE 'businesses-%' GROUP BY d.country,e.products").fetchall()
    out={}
    for row in rows:
        cc,products,n=row[0],row[1],row[2]
        values=json.loads(products or '[]')
        sector=sector_for(' '.join(values))
        out[(cc,sector)]=out.get((cc,sector),0)+n
    return out

def database_bytes(db):
    if db.pg:
        with db.conn() as c: return int(c.execute('SELECT pg_database_size(current_database())').fetchone()[0])
    from pathlib import Path
    return Path(db.path).stat().st_size

def requested_sectors(db):
    with db.conn() as c:
        rows=c.execute("SELECT DISTINCT country,what FROM searches WHERE created_at>=? AND country IS NOT NULL AND what IS NOT NULL",[time.time()-7*86400]).fetchall()
    return {(r[0],sector_for(r[1])) for r in rows if sector_for(r[1])!='other'}

def grow(db,pool,target=20000,per_sector=100,seconds=1500,max_db_mb=420,log=print,requested_only=False):
    from .collect import overture
    from .catalog import ingest_places
    end=time.monotonic()+seconds
    available=overture.sector_counts(pool)
    have=counts(db)
    metadata=overture.pool_metadata(pool)
    release=metadata.get('release','unknown')
    added=examined=0; reason='coverage_complete'; limited=False
    last_report=time.monotonic()
    publish_report(db,have,available,release,per_sector,0,'collecting',False,max_db_mb,log=log)
    requested=requested_sectors(db)
    groups=sorted((pair for pair in available if not requested_only or pair in requested),key=lambda pair:(0 if pair in requested else 1,have.get(pair,0)/max(1,per_sector),hashlib.sha256((':'.join(pair)).encode()).hexdigest()))
    with db.conn() as c: cursors={row[0]:row[1] for row in c.execute("SELECT key,value FROM meta WHERE key LIKE 'sector_cursor:%'")}
    size=database_bytes(db)
    for cc,sector in groups:
        if time.monotonic()>=end: reason='time_limit';break
        if added>=target: reason='run_target';break
        if max_db_mb and size>=max_db_mb*1024*1024: reason='storage_limit';limited=True;break
        need=max(0,per_sector-have.get((cc,sector),0))
        cursor_key='sector_cursor:v3:'+release+':'+cc+':'+sector
        cursor=int(cursors.get(cursor_key,'0'))
        while need and cursor<available[(cc,sector)] and added<target and time.monotonic()<end:
            rows=list(overture.take_sector(pool,cc,sector,cursor,min(need,target-added,50)))
            if not rows:break
            cursor+=len(rows);examined+=len(rows)
            new=ingest_places(db,cc,rows);added+=new
            have[(cc,sector)]=have.get((cc,sector),0)+new
            need=max(0,per_sector-have[(cc,sector)])
            db.set_meta(cursor_key,str(cursor))
        if examined and examined%250<50:size=database_bytes(db)
        if time.monotonic()-last_report>=300:
            publish_report(db,have,available,release,per_sector,added,'collecting',False,max_db_mb,log=log)
            last_report=time.monotonic()
        log(f'Coverage {cc}/{sector}: {have.get((cc,sector),0)}/{per_sector}; {added} new this run',flush=True)
    if requested_only and reason=='coverage_complete': reason='requested_updates_complete'
    return publish_report(db,have,available,release,per_sector,added,reason,limited,max_db_mb,fresh=True)

def publish_report(db,have,available,release,per_sector=100,added=0,reason='collecting',limited=False,max_db_mb=420,log=print,fresh=False):
    from .pages import countries
    if fresh or not have: have=counts(db)  # a full recount only at the end: it scans every business, which slows the site on a small database
    all_codes=sorted(set(dict(countries()))|{cc for cc,_ in available})
    if reason=='coverage_complete' and any(have.get((cc,key),0)<per_sector for cc in all_codes for key,_,_ in SECTORS): reason='source_shortage'
    report={'at':time.time(),'target':per_sector,'release':release,'new':added,'database_mb':round(database_bytes(db)/1024**2,1),
            'storage_limit_mb':max_db_mb,'limited':limited,'reason':reason,'sectors':[{'key':k,'label':label} for k,label,_ in SECTORS],
            'countries':[{'code':cc,'total':sum(n for (code,_),n in have.items() if code==cc),'sectors':{
                key:{'count':have.get((cc,key),0),'available':available.get((cc,key),0)} for key,_,_ in SECTORS}} for cc in all_codes]}
    db.set_meta('business_coverage',json.dumps(report,separators=(',',':')))
    log(json.dumps({k:report[k] for k in ('new','reason','database_mb','release')}),flush=True)
    return report
