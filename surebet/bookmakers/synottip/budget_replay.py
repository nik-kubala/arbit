"""Bez siete: kontrafaktuálne plánovanie nad prvým úplným rozsahom strán každej kategórie.

python -m surebet.bookmakers.synottip.budget_replay CAPTURE [--overlap FILE]
"""
from __future__ import annotations

import argparse
import json
import math
import resource
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

from ...ingestion.overlap import (PROVENANCE_VERIFIED, SCHEMA, ScheduledTask, parse_overlap_snapshot,
                                 select_capacity_aware_batch)
from ..tipos.api import decode, walk
from .mapping import prematch


@dataclass(frozen=True)
class Row:
    fid: str
    horizon: float
    markets: int
    classified: int
    selections: int
    declared: int | None
    cost: int


def load(root):
    pending, opened, pages = {}, {}, {}
    wall = None
    for line in (root / 'events.jsonl').open():
        x = json.loads(line)
        k, rid = x['kind'], x.get('requestId')
        if wall is None and k in ('resp', 'resp_extra'):
            date = next((v for a,v in x.get('headers', {}).items() if a.lower()=='date'), None)
            if date:
                wall = parsedate_to_datetime(date).timestamp() - x['t']
        if k == 'req' and x['url'].endswith('/GetWebStandardEvents'):
            pending[rid] = x['post']
        if k != 'body' or rid not in pending:
            continue
        p = pending.pop(rid)
        cat = str(p['CategoryID'])
        if cat in pages or p.get('From') or p.get('To'):
            continue
        file = (root / x['file']).resolve()
        if not file.is_relative_to(root.resolve()):
            raise ValueError('capture body outside root')
        d = decode(json.loads(file.read_bytes()), 'Events') or {}
        count = d.get('UnpaginatedEventCount')
        if not isinstance(count, int) or wall is None:
            continue
        if p['Skip']==0:
            opened[cat] = (count, [], set())
        if cat not in opened:
            continue
        n, batch, ids = opened[cat]
        if n!=count or p['Skip']!=len(ids):
            del opened[cat]
            continue
        tree = list(walk(d.get('EventTree') or {}))
        part = {str(e['Id']) for _,e in tree}
        if len(tree)>p['Top'] or len(part)!=len(tree) or ids & part or any(str(path[0]['Id'])!=cat for path,e in tree):
            del opened[cat]
            continue
        ids.update(part)
        batch.append((tree,x['bytes'],p['Top']))
        if len(ids)==n:
            pages[cat]=batch
            del opened[cat]
    if not pages or wall is None:
        raise ValueError('no complete capture')
    out={}
    for cat,batch in pages.items():
        out[cat]=[]
        for tree,size,top in batch:
            weights=[len(json.dumps(e,ensure_ascii=False,separators=(',',':'))) for _,e in tree]
            total=sum(weights)
            rows=[]
            for (p,e),weight in zip(tree,weights):
                f=prematch(p[0]['Name'],p,e,confirmed_at=wall,max_age=300)
                if e.get('IsLive') or f.start is None or f.start<=wall:
                    continue
                rows.append(Row(f.id,f.start-wall,len(f.markets),sum(m.semantics is not None for m in f.markets),sum(len(m.selections) for m in f.markets),f.declared_markets,round(size*weight/total)))
            out[cat].append((rows,size,top))
    return out,wall


def cohort(rows,wall):
    # Transparent synthetic workload: sparse, deterministic, spans the offer; not a claim about matching.
    candidates=sorted((r for r in rows.values() if r.classified and r.horizon>2100),key=lambda r:r.fid)
    selected=candidates[::max(1,len(candidates)//8)][:8]
    return parse_overlap_snapshot(dict(schema=SCHEMA,version=1,generated_at=wall,ttl_sec=3600,books={'Synottip':{r.fid:dict(bookmaker_count=2+i%4,identity_provenance='verified_anchor',identity_confidence=1,compatible_market_families=min(r.classified,1+i),active_arb_candidate=i==0) for i,r in enumerate(selected)}}))


def quant(hist,ps):
    total=sum(hist.values()); acc=0; result=[]
    for val,n in sorted(hist.items()):
        acc+=n
        while len(result)<len(ps) and acc>=math.ceil(total*ps[len(result)]/100):
            result.append(val)
    return result


def simulate(pages,wall,snapshot,validated,strategy,slots=2100,warm=300):
    rows={r.fid:r for batch in pages.values() for part,_,_ in batch for r in part}; cats=sorted(pages)
    cycle=[0]*len(cats); ci=pi=0; batch=[]; last={}; eligible=snapshot.books.get('Synottip',{}); fees=Counter(); cost=0
    intervals=defaultdict(Counter); ages=defaultdict(Counter); all_exp=total=0; cpu=time.process_time()
    for t in range(slots):
        verified=eligible if snapshot.generated_at<=wall+t and snapshot.is_fresh(wall+t) else {}
        def hot(r):
            e=verified.get(r.fid); return bool(e and e.identity_provenance in PROVENANCE_VERIFIED and e.compatible_market_families and r.classified)
        fast=[]
        if strategy=='C' and t%5==4:  # other 4 slots ALWAYS advance the comprehensive cursor
            for fid,e in verified.items():
                r=rows.get(fid)
                if not r or not hot(r) or fid not in last or r.horizon<=t: continue
                target=(15 if r.horizon-t<86400 else 30)*e.priority_multiplier()
                if t-last[fid]>=target:
                    fast.append(ScheduledTask(fid,t-last[fid],target,True,active_arb=e.active_arb_candidate))
        if fast:
            fid,=select_capacity_aware_batch(fast,batch_size=1,available_rps=1).selected_ids
            part=[rows[fid]]; size=part[0].cost; kind='detail'
        else:
            cat=cats[ci]; filtered=strategy=='B' and cycle[ci]%2==1 and cat in validated
            if pi==0:
                batch=pages[cat]
                if filtered:
                    near=[r for part,_,_ in batch for r in part if 0<r.horizon-t<72*3600]; top=batch[0][2]
                    batch=[(near[i:i+top],sum(r.cost for r in near[i:i+top]) or 128,top) for i in range(0,max(1,len(near)),top)]
            part,size,_=batch[pi]; kind='filtered' if filtered else 'full'; pi+=1
            if pi==len(batch):
                cycle[ci]+=1; ci=(ci+1)%len(cats); pi=0
        cost+=size; fees[kind]+=1
        def groups(r):
            return ('all','priority' if hot(r) else 'background','<24h' if r.horizon<86400 else '1-3d' if r.horizon<259200 else '>=3d')
        for r in part:
            if r.horizon<=t: continue
            if t>=warm and r.fid in last:
                for g in groups(r): intervals[g][t-last[r.fid]]+=r.markets
            last[r.fid]=t
        if t>=warm and (t-warm)%5==0:
            for r in rows.values():
                if r.horizon<=t: continue
                age=t-last[r.fid] if r.fid in last else t+1
                for g in groups(r): ages[g][age]+=r.markets
                if r.classified: ages['classified'][age]+=r.classified
                total+=r.markets; all_exp+=r.markets*(r.fid not in last or age>300)
    return dict(requests=dict(fees),events_seen=len(last),markets_seen=sum(rows[f].markets for f in last),classified_seen=sum(rows[f].classified for f in last),estimated_MB_h=round(cost/slots*3600/1e6,2),expired_pct=round(100*all_exp/max(1,total),4),age={g:quant(h,[50,90,95,99]) for g,h in ages.items()},interval={g:quant(h,[50,90,95]) for g,h in intervals.items()},completed_passes_min=min(cycle),cpu_s=round(time.process_time()-cpu,3))


def main():
    ap=argparse.ArgumentParser(description=__doc__); ap.add_argument('capture',type=Path); ap.add_argument('--overlap',type=Path); ap.add_argument('--validated',type=Path,required=True); a=ap.parse_args()
    pages,wall=load(a.capture); rows={r.fid:r for batch in pages.values() for part,_,_ in batch for r in part}
    valid={k for k,v in json.loads(a.validated.read_text())['categories'].items() if set(v['projected'])=={'ok'}}
    snap=parse_overlap_snapshot(json.loads(a.overlap.read_text())) if a.overlap else cohort(rows,wall)
    result=dict(model='frozen first complete category rounds; 1 slot/s, 300 s warmup, sample ages every 5 s; detail projects listed markets, bytes proportional to decoded event size; no candidate load',cohort='supplied' if a.overlap else 'synthetic',categories=len(pages),events=len(rows),native_markets=sum(r.markets for r in rows.values()),classified=sum(r.classified for r in rows.values()),selections=sum(r.selections for r in rows.values()),detailcount_gaps=sum(r.markets!=r.declared for r in rows.values()),f2_categories=sorted(valid),policies={s:simulate(pages,wall,snap,valid,s) for s in 'ABC'})
    result['max_rss_platform_units']=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__': main()
