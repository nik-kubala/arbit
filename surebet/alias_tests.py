"""Testy aliasov účastníkov a vrstvy 2 (WP2.B1/B3, plán 8.5 / 10.4):

- AMBIGUOUS nikdy nevytvorí alias (učenie je len z MATCH: kotvy tier 1,
  MATCH vrstvy 3 s jednoznačnou orientáciou).
- Alias poisoning guard: jeden zlý dôkaz nealiasuje konfliktnú triedu
  (ženy/B/U19 vs seniori).
- Zrušenie aliasu re-resolvuje závislé fixture_linky (meta alias_ids).
- Koroborovaná výučba: ≥3 NEZÁVISLÉ pair_keys (cykly/zápasy) -> alias entity,
  potom alias-E4 pomôže novým slabším párom (recall gain bez nových falošných
  spojení, brány 11.6 sa merajú v match_eval --store).
- Vrstva 2: skupiny IDENTICKÉ s bezcache behom; strata registra = stateless
  so správaním bez registra; overrides zo zrkadla prežijú (plán 8.5)."""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from surebet import matcher as MM
from surebet.match_store import MatchStore, identity_hash
from surebet.models import Event, Quote

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)


def ev(eid: str, home: str, away: str, book: str | None = None, dt: int = 0,
       live: bool = False, sport: str = "soccer", league: str = "Liga") -> Event:
    e = Event(eid, sport, league, home, away, T0 + timedelta(minutes=dt), live=live)
    e.add_quote("h2h", "home", Quote(book or eid.split(":")[0], 2.0))
    e.add_quote("h2h", "draw", Quote(book or eid.split(":")[0], 3.4))
    e.add_quote("h2h", "away", Quote(book or eid.split(":")[0], 3.8))
    e.add_quote("totals_2.5", "over", Quote(book or eid.split(":")[0], 1.9))
    e.add_quote("totals_2.5", "under", Quote(book or eid.split(":")[0], 1.9))
    return e


def _joined(res) -> set:
    return {tuple(sorted(e.members)) for e in res.confirmed if len(e.members or []) > 1}


def run() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="alias-tests-"))
    tier3 = MM._tier3_on()

    # ---------- 1. AMBIGUOUS nikdy nevytvorí alias ----------
    st = MatchStore(path=str(tmp / "amb.sqlite3"))
    st.load_aliases()
    # súrodenci v opačnom poradí (R4): AMBIGUOUS hypotéza, nie potvrdené spojenie
    srcs = [[ev("a:1", "Zverev A.", "Zverev M.")], [ev("b:2", "Zverev M.", "Zverev A.")]]
    r = MM.resolve(srcs, store=st)
    assert r.provisional and not (MM._tier3_on() and _joined(r)), "R4 je hypotéza, nie confirmed"
    assert not any(v for k, v in st._corrob.items() if next(iter(v), {})), \
        "AMBIGUOUS zapísal koroboračný dôkaz – alias by sa mohol naučiť"
    assert st.status()["aliases"] == 0, "AMBIGUOUS vytvoril alias"
    st.close()

    # ---------- 2. poisoning guard: konfliktná trieda sa nealiasuje ----------
    st = MatchStore(path=str(tmp / "guard.sqlite3"))
    st.load_aliases()
    # priamy alias je vec review; guard testuje koroboráciu:
    for i in range(5):          # 5 (nad rámec 3) dôkazov medzi senior a U19
        st.note_pair_evidence("soccer", "slavia praha", "slavia praha u19", f"p{i}", 3)
    n = st.learn_alias_from_corrob()
    assert n == 0, f"konfliktná trieda (senior vs U19) sa aliasovala: {n}"
    assert st.status()["aliases"] == 0
    # ŽENY vs seniori: tiež konflikt triedy
    for i in range(5):
        st.note_pair_evidence("soccer", "sparta praha", "sparta praha zeny", f"w{i}", 3)
    assert st.learn_alias_from_corrob() == 0, "ženy sa aliasovali so seniormi"
    assert st.status()["aliases"] == 0
    st.close()

    # ---------- 3. koroborované učenie + alias-E4 recall gain ----------
    from . import config as _cfg
    _old_t3 = _cfg.MATCH_TIER3
    _cfg.MATCH_TIER3 = True     # učenie z tier 3 MATCH (aplikačný režim: MATCH_TIER3=1)
    st = MatchStore(path=str(tmp / "learn.sqlite3"))
    st.load_aliases()
    try:
        for i in range(3):      # tri nezávislé zápasy (iné fixture ID -> iné pair_keys)
            srcs = [[ev(f"a:{i}", "SK Slovan", f"Tím {i}")], [ev(f"b:{i}", "Slovan Bratislava", f"Tím {i}")]]
            r = MM.resolve(srcs, store=st)
            assert _joined(r), f"cyklus {i}: pár sa má spojiť dôkazmi (nie aliasom)"
            if i < 2:
                assert st.status()["aliases"] == 0, "alias pred 3. svedkom nesmie vzniknúť"
            else:
                assert st.status()["aliases"] == 2, "3. NEZÁVISLÝ svedok alias nevyučil"
        srcs = [[ev("a:3", "SK Slovan", "Tím 3")], [ev("b:3", "Slovan Bratislava", "Tím 3")]]
        MM.resolve(srcs, store=st)
        assert st.status()["aliases"] == 2, st.status()   # 'slovan' ~ 'bratislava slovan'
        probe = [[ev("a:9", "SK Slovan", "Vsetín", book="A")],
                 [ev("b:9", "Slovan Bratislava", "Vsetin", book="B")]]
        r = MM.resolve(probe, store=st)
        assert ("a:9", "b:9") in _joined(r), "alias-E4 nespájil pár, ktorý má spájať"
        assert st.alias_e4("soccer", "slovan", "bratislava slovan"), "lookup aliasu zlyhal"
        st.flush(5)
    finally:
        st.close()
        _cfg.MATCH_TIER3 = _old_t3
    # perzistencia + reopen: aliasy aj koroborácia prežijú
    st = MatchStore(path=str(tmp / "learn.sqlite3"))
    st.load()
    assert st.status()["aliases"] == 2 and st.alias_e4("soccer", "slovan", "bratislava slovan")
    assert st.status()["corrob_pairs"] >= 1, "koroborácia sa nezachovala"
    # hits (provenance): alias-e4 zásahy sa spočítajú a perzistujú
    st.alias_e4("soccer", "slovan", "bratislava slovan")
    st.persist_corrob()
    row = st._conn.execute("SELECT hits FROM participant_alias WHERE norm_name='slovan' "
                          "AND status='active'").fetchone()
    assert row and row["hits"] >= 1, "hits aliasu sa nezapočítali"

    # ---------- 4. zrušenie aliasu: re-resolve závislých linkov ----------
    aid = st._conn.execute("SELECT id FROM participant_alias WHERE norm_name='slovan' "
                           "AND status='active'").fetchone()["id"]
    # fixture_link s alias_ids odkazujúci na alias
    st.record_decisions([{"bookmaker": "A", "fixture_id": "9", "phase": "prematch",
                          "identity_hash": "hx", "status": "match", "orientation": "same",
                          "canonical_event_id": "ev:x", "alias_ids": [aid],
                          "start_ts": 86400.0}])
    st.flush(5)
    dep = st.alias_dependants(aid)
    assert ("A", "9", "prematch") in dep, f"alias_ids závislosť sa nenašla: {dep}"
    assert st.revoke_alias("soccer", "slovan") is True
    assert st.alias_e4("soccer", "slovan", "bratislava slovan") is False
    assert st.lookup("A", "9", "prematch", "hx") is None, "závislý link po revoke zostal v cache"
    assert not st.alias_dependants(aid)
    # po revoke: pár sa rozhodne znova bez aliasu; rovnaké mená stačia dôkazmi E2+E4
    r = MM.resolve(probe, store=st)     # rovnaké mená: dôkazy E2+E4 -> stále match bez aliasu
    assert ("a:9", "b:9") in _joined(r), "zrušenie aliasu nesmie rozbiť dôveryhodné spojenia"
    assert st.revoke_alias("soccer", "neexistuje") is False
    st.close()

    # ---------- 5. vrstva 2: skupiny identické s bezcache behom ----------
    st = MatchStore(path=str(tmp / "tier2.sqlite3"))
    srcs = [[ev("a:1", "Plzen", "Sparta"), ev("a:2", "Bohumín", "Karviná")],
            [ev("b:2", "Plzeň", "Sparta", book="B")],
            [ev("c:3", "Karviná", "Bohumín", book="C")]]
    r1 = MM.resolve([list(s) for s in srcs], store=st)
    st.flush(5)
    r2 = MM.resolve([list(s) for s in srcs], store=st)      # druhý cyklus: reuse
    r3 = MM.resolve([list(s) for s in srcs])                 # stateless kontrola
    assert _joined(r2) == _joined(r3), "cachované skupiny sa líšia od bezcache behu"
    assert {len(e.members) for e in r2.confirmed} == {len(e.members) for e in r3.confirmed}
    # identity churn: zmenený zápas idú cez sken (nová identita = nové rozhodnutie)
    srcs2 = [[list(s) for s in srcs][0], [ev("b:2", "Plzen B", "Sparta", book="B")],
             [ev("c:3", "Karviná", "Bohumín", book="C")]]
    r4 = MM.resolve(srcs2, store=st)
    r5 = MM.resolve([list(s) for s in srcs2])
    assert _joined(r4) == _joined(r5), "churn pád cez cache zmenil skupiny"
    st.close()

    # ---------- 6. strata registra: stateless, rovnaké skupiny, overrides zo zrkadla ----------
    f = tmp / "lost.sqlite3"
    st = MatchStore(path=str(f))
    r = MM.resolve([[ev("z:1", "Omega", "Alfa", book="Z")], [ev("y:2", "Omega", "Alfa", book="Y")]],
                    store=st)
    st.flush(5)
    st.add_override("pair", "q:1|x:2", "different")
    st.close()
    # súbor sa zradí (aj zálohy): obnova nie je možná -> stateless
    with open(f, "r+b") as fh:
        fh.seek(0)
        fh.write(b"NIE JE SQLITE" * 4096)
    for b in Path(str(f)).parent.glob(Path(str(f)).name + ".backup-*"):
        with open(b, "r+b") as fh:
            fh.seek(0)
            fh.write(b"NIE JE ZALOHA" * 4096)
    st = MatchStore(path=str(f))
    assert st.health["stateless"] and not st.health["ok"], "stratej register má byť stateless"
    assert st.different_pairs() == {"q:1|x:2"}, "overrides zo zrkadla sa stratili"
    srcs = [[ev("z:1", "Omega", "Alfa", book="Z")], [ev("y:2", "Omega", "Alfa", book="Y")]]
    rloss = MM.resolve(srcs, store=st)
    rplain = MM.resolve([list(s) for s in srcs])
    assert _joined(rloss) == _joined(rplain), "stateless skupiny sa líšia"
    assert rloss.confirmed and rplain.confirmed
    st.close()

    # ---------- 7. tier-2 lookup rešpektuje identity hash a verziu pravidiel ----------
    st = MatchStore(path=str(tmp / "inv.sqlite3"))
    e = ev("a:1", "Plzen", "Sparta")
    h = identity_hash(e, True) if tier3 else identity_hash(e)
    st.record_decisions([{"bookmaker": "a", "fixture_id": "1", "phase": "prematch",
                          "identity_hash": h, "status": "match", "orientation": "same",
                          "canonical_event_id": "ev:aa", "start_ts": 86400.0}])
    st.flush(5)
    assert st.lookup("a", "1", "prematch", h) is not None
    assert st.lookup("a", "1", "prematch", "iny-hash") is None
    assert st.lookup("a", "1", "prematch", h, rule_version="99") is None
    e2 = ev("a:1", "Plzen", "Sparta", dt=10)          # 10 min -> iný 5-min bucket
    assert identity_hash(e2, True if tier3 else None) != h, "bucket začiatku nefunguje"
    st.close()

    print(f"alias_tests: OK (tier3={'1' if MM._tier3_on() else '0'})")


if __name__ == "__main__":
    run()
