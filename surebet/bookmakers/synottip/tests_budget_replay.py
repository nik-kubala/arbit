"""Tie isté sloty; chýbajúci/diagnostický/starnúci signál nesmie získať cielený detail."""
from ...ingestion.overlap import SCHEMA, parse_overlap_snapshot
from .budget_replay import Row, simulate


def run():
    pages = {str(i): [([Row(str(i), 500000, 10, 4, 20, 10, 1500)],1500,100)] for i in range(40)}
    def sim(strategy, prov='verified_registry', generated=0, ttl=1000):
        snap = parse_overlap_snapshot(dict(schema=SCHEMA, version=1, generated_at=generated, ttl_sec=ttl,
            books={'Synottip': {'5':dict(bookmaker_count=5, identity_provenance=prov, identity_confidence=0.99,
                active_arb_candidate=True, compatible_market_families=4)}}))
        return simulate(pages,0,snap,set(),strategy,slots=500,warm=100)
    fast=sim('C'); full=sim('A'); assert fast['requests']['detail']>0
    assert sum(fast['requests'].values())==sum(full['requests'].values())==500
    assert fast['age']['priority'][2]<full['age']['priority'][2]
    assert fast['completed_passes_min']>=10 and fast['markets_seen']==400
    for kwargs in ({'prov':'diagnostic_high'}, {'generated':501}, {'generated':-2000}):
        assert sim('C',**kwargs)['requests']==full['requests']


if __name__=='__main__': run()
