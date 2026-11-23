"""Testy aliasov účastníkov a vrstvy 2 (WP2.B1/B3, plán 8.5 / 10.4, sprísnené 23. 11.):

- AMBIGUOUS nikdy nevytvorí alias.
- Alias sa učí LEN z overených dôkazov: kotva v overenom mennom priestore (tier 1)
  alebo potvrdenie operátora (tier 0). Tier 3 MATCH (podobnosť mien) je len kandidát –
  ani opakovanie ho nepovýši.
- Poisoning guard: konfliktná trieda (ženy/B/U19 vs seniori) a krátke podmnožinové
  meno („Cerro“ ⊂ „Cerro Porteno“, R2) sa z kotiev nealiasuje.
- Generalizácia: naučený alias spojí NOVÝ zápas bez kotvy, ktorý pred učením nespojil.
- Idempotencia, tranzitívny guard, revokácia bez vzkriesenia, linky po učení v procese.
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
       live: bool = False, sport: str = "soccer", league: str = "Liga",
       refs: dict | None = None) -> Event:
    e = Event(eid, sport, league, home, away, T0 + timedelta(minutes=dt), live=live,
              refs=dict(refs or {}))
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

    # ---------- 2. poisoning guard: konfliktná trieda sa nealiasuje ani z kotiev ----------
    st = MatchStore(path=str(tmp / "guard.sqlite3"))
    st.load_aliases()
    for i in range(5):          # 5 overených (tier 1) dôkazov medzi senior a U19
        st.note_pair_evidence("soccer", "slavia praha", "slavia praha u19", f"p{i}", 1)
    n = st.learn_alias_from_corrob()
    assert n == 0, f"konfliktná trieda (senior vs U19) sa aliasovala: {n}"
    for i in range(5):
        st.note_pair_evidence("soccer", "sparta praha", "sparta praha zeny", f"w{i}", 1)
    assert st.learn_alias_from_corrob() == 0, "ženy sa aliasovali so seniormi"
    for i in range(5):          # R2: jedno slovo ⊂ viacslovné meno – z kotiev nikdy
        st.note_pair_evidence("soccer", "cerro", "cerro porteno", f"c{i}", 1)
    assert st.learn_alias_from_corrob() == 0, "krátke podmnožinové meno sa aliasovalo z kotiev"
    assert st.status()["aliases"] == 0
    # lexikálna väzba (E1+) bez konfliktu: jedna overená kotva stačí
    st.note_pair_evidence("soccer", "cluj napoca u", "cluj csu napoca", "k1", 1)
    assert st.learn_alias_from_corrob() == 1, "lexikálne previazané mená z jednej kotvy nevyučené"
    st.close()

    from . import config as _cfg
    _old_t3 = _cfg.MATCH_TIER3
    _cfg.MATCH_TIER3 = True     # aplikačný režim tieňa: MATCH_TIER3=1
    try:
        # ---------- 3. tier 3 MATCH je len kandidát: opakovanie nepovýši ----------
        st = MatchStore(path=str(tmp / "cand.sqlite3"))
        st.load_aliases()
        for i in range(4):      # štyri nezávislé zápasy, rovnaká liga = korobora
            srcs = [[ev(f"a:{i}", "SK Slovan", f"Tím {i}")], [ev(f"b:{i}", "Slovan Bratislava", f"Tím {i}")]]
            r = MM.resolve(srcs, store=st)
            assert _joined(r), f"cyklus {i}: pár sa má spojiť dôkazmi (nie aliasom)"
        assert st.status()["aliases"] == 0, "tier 3 opakovanie vyučilo alias bez overenia"
        cand = [c for c in st.candidate_aliases() if "slovan" in (c["na"], c["nb"])]
        assert cand and cand[0]["witnesses"] == {3: 4}, cand
        st.close()

        # ---------- 4. učenie z kotiev + generalizácia na nový zápas ----------
        f = tmp / "learn.sqlite3"
        probe = [[ev("t:90", "Shanghai Pudong Development Bank", "Wuhan", book="T", sport="soccer", league="")],
                 [ev("f:90", "Shanghai Baoshan", "Wuhan", book="F", sport="soccer", league="")]]
        st = MatchStore(path=str(f))
        st.load_aliases()
        r = MM.resolve([list(s) for s in probe], store=st)
        assert ("f:90", "t:90") not in _joined(r), "kontrola: bez aliasu sa pár nesmie spojiť"

        def anchored(i: int) -> list:
            ref = {"sportradar": f"9000{i}"}
            return [[ev(f"t:{i}", "Shanghai Pudong Development Bank", f"Súper {i}", book="T", sport="soccer",
                        league="Čína / Super liga", refs=ref)],
                    [ev(f"f:{i}", "Shanghai Baoshan", f"Súper {i}", book="F", sport="soccer",
                        league="CSL", refs=ref)]]
        r = MM.resolve(anchored(1), store=st)
        assert ("f:1", "t:1") in _joined(r), "kotva sa nespojila"
        assert st.status()["aliases"] == 0, "mená bez lexikálnej väzby: 1 kotva nestačí"
        for _ in range(2):      # idempotencia: rovnaký zápas = ten istý svedok
            MM.resolve(anchored(1), store=st)
        assert st.status()["aliases"] == 0, "opakovaný ten istý zápas sa počítal ako nový svedok"
        MM.resolve(anchored(2), store=st)
        assert st.status()["aliases"] == 2, f"2. nezávislá kotva alias nevyučila: {st.status()}"
        assert st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai")
        row = st._conn.execute("SELECT source, evidence_json FROM participant_alias "
                               "WHERE norm_name='baoshan shanghai' AND status='active'").fetchone()
        assert row["source"] == "anchor" and '"tiers": [1]' in row["evidence_json"], dict(row)
        ents = st._conn.execute("SELECT COUNT(*) FROM entity").fetchone()[0]
        for i in (1, 2):        # reprocessing: žiadne duplicitné aliasy/entity
            MM.resolve(anchored(i), store=st)
        assert st.status()["aliases"] == 2
        assert st._conn.execute("SELECT COUNT(*) FROM entity").fetchone()[0] == ents
        # generalizácia: nový zápas bez kotvy (iný súper, iná liga) sa spojí vďaka aliasu
        r = MM.resolve([list(s) for s in probe], store=st)
        assert ("f:90", "t:90") in _joined(r), "alias nepomohol novému zápasu"
        st.flush(5)
        # oprava 23. 11.: alias naučený v procese má id -> linky cyklu sa zapisujú (predtým KeyError)
        assert st._conn.execute("SELECT COUNT(*) FROM fixture_link WHERE fixture_id='90'").fetchone()[0] >= 1, \
            "linky po naučení aliasu sa nezapísali"

        # ---------- 5. tranzitívny guard: chybná kotva neprilepí cudzie meno k entite ----------
        for i in (3, 4):        # dve „kotvy“ Baoshan ~ Shenhua (chybné dáta zdroja)
            ref = {"sportradar": f"9100{i}"}
            MM.resolve([[ev(f"t:{i}", "Shanghai Shenhua", f"Súper {i}", book="T", sport="soccer",
                            league="CSL", refs=ref)],
                        [ev(f"f:{i}", "Shanghai Baoshan", f"Súper {i}", book="F", sport="soccer",
                            league="CSL", refs=ref)]], store=st)
        assert not st.alias_e4("soccer", "shanghai shenhua", "bank development pudong shanghai", count=False), \
            "tranzitívne zlúčenie bez priameho dôkazu"
        assert st.status()["aliases"] == 2
        st.flush(5)
        st.close()

        # ---------- 6. perzistencia: aliasy aj kandidáti prežijú reštart ----------
        st = MatchStore(path=str(f))
        st.load()
        assert st.status()["aliases"] == 2 and st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai")
        assert st.status()["corrob_pairs"] >= 1, "koroborácia sa nezachovala"
        r = MM.resolve([list(s) for s in probe], store=st)
        assert ("f:90", "t:90") in _joined(r), "alias po reštarte nepomohol"
        st.persist_corrob()
        hits = st._conn.execute("SELECT SUM(hits) FROM participant_alias WHERE status='active'").fetchone()[0]
        assert hits and hits >= 1, "hits aliasu sa nezapočítali"
        row = st._conn.execute("SELECT id FROM participant_alias WHERE norm_name='baoshan shanghai' "
                               "AND status='active'").fetchone()

        # ---------- 7. revokácia: závislé linky preč, žiadne vzkriesenie ----------
        aid = int(row["id"])
        st.record_decisions([{"bookmaker": "F", "fixture_id": "x9", "phase": "prematch",
                              "identity_hash": "hx", "status": "match", "orientation": "same",
                              "canonical_event_id": "ev:x", "alias_ids": [aid], "start_ts": 86400.0}])
        st.flush(5)
        assert ("F", "x9", "prematch") in st.alias_dependants(aid)
        assert st.revoke_alias("soccer", "baoshan shanghai") is True
        assert not st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai", count=False)
        assert st.lookup("F", "x9", "prematch", "hx") is None, "závislý link po revoke zostal"
        assert not st.alias_dependants(aid)
        for i in (1, 2, 1, 2):  # tie isté kotvy znova: alias sa NESMIE vzkriesiť
            MM.resolve(anchored(i), store=st)
        assert not st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai", count=False), "revokovaný alias vzkriesený"
        r = MM.resolve([list(s) for s in probe], store=st)
        assert ("f:90", "t:90") not in _joined(r), "po revokácii sa nový zápas stále spája"
        assert st.revoke_alias("soccer", "neexistuje") is False
        st.flush(5)
        st.close()
        st = MatchStore(path=str(f))
        st.load()
        assert not st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai", count=False), "revokácia neprežila reštart"
        MM.resolve(anchored(1), store=st)
        assert not st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai", count=False), "vzkriesenie po reštarte"
        # operátor môže alias výslovne obnoviť (zruší blok)
        assert st.add_alias("soccer", "baoshan shanghai", "bank development pudong shanghai") is not None
        assert st.alias_e4("soccer", "bank development pudong shanghai", "baoshan shanghai", count=False)
        st.close()

        # ---------- 8. potvrdenie operátora (tier 0) učí aj tam, kde kotvy nesmú ----------
        st = MatchStore(path=str(tmp / "op.sqlite3"))
        st.load_aliases()
        st.add_override("pair", "a:7|b:7", "same")
        r = MM.resolve([[ev("a:7", "Cerro", "Nacional", book="A")],
                        [ev("b:7", "Cerro Porteno", "Nacional", book="B")]], store=st)
        assert ("a:7", "b:7") in _joined(r)
        assert st.alias_e4("soccer", "cerro", "cerro porteno", count=False), "operátor alias nevyučil"
        src = st._conn.execute("SELECT source FROM participant_alias WHERE norm_name='cerro' "
                               "AND status='active'").fetchone()["source"]
        assert src == "review", src
        st.close()

        # ---------- 9. prepojenie súťaží z overených kotiev = nezávislá korobora ----------
        f9 = tmp / "comp.sqlite3"
        st = MatchStore(path=str(f9))
        st.load_aliases()
        # E2/E4 pár, ligy textovo nesúvisia (rôzne knihy) -> bez prepojenia len AMBIGUOUS
        cprobe = [[ev("t:80", "Henan Songshan Longmen", "Qingdao", book="T", league="Čína / Super liga")],
                  [ev("f:80", "Henan", "Qingdao", book="F", league="CSL")]]
        r = MM.resolve([list(s) for s in cprobe], store=st)
        assert ("f:80", "t:80") not in _joined(r), "bez prepojenia súťaží sa E2 pár nesmie spojiť"

        def comp_anchor(i: int) -> list:
            ref = {"sportradar": f"9200{i}"}
            return [[ev(f"t:{70 + i}", f"Domáci {i}", f"Hostia {i}", book="T", league="Čína / Super liga", refs=ref)],
                    [ev(f"f:{70 + i}", f"Domáci {i}", f"Hostia {i}", book="F", league="CSL", refs=ref)]]
        MM.resolve(comp_anchor(1), store=st)
        MM.resolve(comp_anchor(1), store=st)      # ten istý zápas = jeden svedok
        assert st.status()["comp_links"] == 0, "1 kotva nestačí na prepojenie súťaží"
        MM.resolve(comp_anchor(2), store=st)
        assert st.status()["comp_links"] == 1, st.status()
        assert st.status()["aliases"] == 0, "rovnaké mená nesmú vytvoriť alias"
        r = MM.resolve([list(s) for s in cprobe], store=st)
        assert ("f:80", "t:80") in _joined(r), "prepojenie súťaží nepomohlo novému zápasu"
        # iná súťaž tej istej knihy prepojenie nededí
        other = [[ev("t:81", "Henan Songshan Longmen", "Qingdao", book="T", league="Čína / 1. liga")],
                 [ev("f:81", "Henan", "Qingdao", book="F", league="CSL")]]
        assert ("f:81", "t:81") not in _joined(MM.resolve(other, store=st)), "prepojenie sa rozlialo na inú súťaž"
        st.flush(5)
        st.persist_corrob()
        st.close()
        st = MatchStore(path=str(f9))
        st.load()
        assert st.status()["comp_links"] == 1, "prepojenie súťaží neprežilo reštart"
        assert st.revoke_competition_link("soccer", "t/Čína / Super liga", "f/CSL") is True
        for i in (1, 2):                            # tie isté kotvy ho nevzkriesia
            MM.resolve(comp_anchor(i), store=st)
        assert st.status()["comp_links"] == 0, "revokované prepojenie súťaží vzkriesené"
        assert ("f:80", "t:80") not in _joined(MM.resolve([list(s) for s in cprobe], store=st))
        st.close()
    finally:
        _cfg.MATCH_TIER3 = _old_t3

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
