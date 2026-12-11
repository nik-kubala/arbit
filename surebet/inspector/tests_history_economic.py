"""Offline regresné testy ekonomickej konzistencie `write()`/`_upsert_episode` (review #2/#3/#8):
kanonický `since` adoptovanej epizódy na OBEJ projekcii (`opps` PK aj `episodes.since`, vrátane JSON),
odmietnutie oneskorených záznamov (`last < ep_last`) na oboch projekciách, opakovaný pokus po terminálnom
 stave bez duplicitnej epizódy, žiadna falošná reaktivácia starej uzavretej epizódy a `best_profit`
bez sentinel hodnoty pri None/nule/záporných číslach (monotónnosť, on-disk zhoda oboch projekcií)."""
from __future__ import annotations

import os
import tempfile

from .arb_history import ArbHistory
from .tests_arb_history import META, _Clock, _db, _rec


def _opps(h: ArbHistory):
    return h._con.execute("SELECT since, last, profit, best, state FROM opps ORDER BY since").fetchall()


def _eps(h: ArbHistory):
    return h._con.execute("SELECT since, last, profit, best, state FROM episodes ORDER BY since").fetchall()


def test_parent_vector_single_canonical_row_both_projections() -> None:
    """Presný vektor z review: (since,last,profit) (100,110,4),(105,120,5),(106,130,6),(106,125,2) –
    po posune since a oneskorenom zápise musí ostať jediný kanonický riadok (100,130,6) na oboch projekciách."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=105.0, last=120.0, profit=5.0), META)])
        h.write([("A", "run1", _rec(since=106.0, last=130.0, profit=6.0), META)])
        assert _opps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        h.write([("A", "run1", _rec(since=106.0, last=125.0, profit=2.0), META)])   # late: last < ep_last
        assert _opps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["seen_count"] == 3 and ep["best_profit"] == 6.0
        assert [t["kind"] for t in ep["transitions"]] == ["appeared", "profit_changed", "profit_changed"]
        h.close()


def test_shifted_repeated_since_then_terminal_duplicate_retry() -> None:
    """Opakovaný posunutý since + terminál tým istým posunutým since + jeho duplicitný retry:
    žiadna duplicitná epizóda, jediný kanonický riadok na oboch projekciách."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=999.0, last=120.0, profit=5.0), META)])
        h.write([("A", "run1", _rec(since=999.0, last=130.0, profit=6.0), META)])
        h.write([("A", "run1", _rec(since=999.0, last=140.0, profit=6.0, state="invalid"), META)])
        h.write([("A", "run1", _rec(since=999.0, last=140.0, profit=6.0, state="invalid"), META)])  # retry
        assert _opps(h) == [(100.0, 140.0, 6.0, 6.0, "invalid")]
        assert _eps(h) == [(100.0, 140.0, 6.0, 6.0, "invalid")]
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert [t["kind"] for t in ep["transitions"]] == [
            "appeared", "profit_changed", "profit_changed", "invalidated"]
        h.close()


def test_late_write_rejected_both_projections_and_restart_uses_canonical() -> None:
    """Oneskorený zápis nesmie regresovať ani `opps` blob (inak ho restart-interrupted skopíruje do
    epizódy), ani epizódu; oneskorenie s pôvodným aj posunutým since."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=105.0, last=120.0, profit=5.0), META)])
        h.write([("A", "run1", _rec(since=106.0, last=130.0, profit=6.0), META)])
        h.write([("A", "run1", _rec(since=106.0, last=125.0, profit=2.0), META)])   # late, posunuté since
        h.write([("A", "run1", _rec(since=100.0, last=125.0, profit=2.0), META)])   # late, pôvodné since
        assert _opps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        h.close()
        h2 = ArbHistory(path, clock=_Clock())          # restart: interrupted z kanonického blobu
        assert _opps(h2) == [(100.0, 130.0, 6.0, 6.0, "interrupted")]
        ep = h2.episode(h2.episodes()["rows"][0]["episodes"][0]["id"])
        assert ep["latest"]["profit"] == 6.0 and ep["latest"]["best_profit"] == 6.0
        h2.close()


def test_late_terminal_closes_active_episode_at_its_last() -> None:
    """Produkcia 11. 12.: revalidácia pri čítaní posunula `last` (130), koniec z behu dráhy nesie čas
    začiatku výpočtu (125). Koniec sa nesmie zahodiť (epizóda by ostala navždy „aktívna“ v Histórii,
    hoci v Aktívnych už nie je); uzavrie sa v 130 bez regresie času. Aktívny oneskorený zápis ostáva ignorovaný."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=130.0, profit=6.0), META)])
        h.write([("A", "run1", _rec(since=100.0, last=125.0, profit=5.0), META)])            # late active
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "active")]
        h.write([("A", "run1", _rec(since=100.0, last=125.0, profit=6.0, state="invalid"), META)])
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid")]
        assert _opps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid")]
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["state"] == "invalid" and ep["transitions"][-1]["kind"] == "invalidated", ep
        h.write([("A", "run1", _rec(since=140.0, last=150.0, profit=7.0), META)])             # nový výskyt
        # cudzí oneskorený terminál (iný since, bez aliasu) nesmie uzavrieť ani prepísať bežiaci výskyt
        h.write([("A", "run1", _rec(since=90.0, last=95.0, profit=9.0, state="invalid"), META)])
        h.write([("A", "run1", _rec(since=135.0, last=145.0, profit=9.0, state="invalid"), META)])
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid"), (140.0, 150.0, 7.0, 7.0, "active")], _eps(h)
        h.close()


def test_canonical_json_since_and_pk() -> None:
    """JSON v `opps` (a latest snapshot epizódy) nesie kanonický since adoptovanej epizódy, nie prichádzajúci."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=105.0, last=120.0, profit=5.0), META)])
        page = h.page("A")
        assert len(page) == 1
        assert page[0]["active_since"] == 100.0 and page[0]["first_seen"] == 100.0
        assert page[0]["last_seen"] == 120.0 and page[0]["profit"] == 5.0
        ep = h.episode(h.episodes()["rows"][0]["episodes"][0]["id"])
        assert ep["latest"]["active_since"] == 100.0 and ep["latest"]["first_seen"] == 100.0
        h.close()


def test_no_false_reactivation_of_old_closed_episode() -> None:
    """Starý uzavretý výskyt nesmie ožiť neskorým aktívnym replayom (pôvodné ani cudzie since); malformed
    riadok since>last bez adoptovateľného cieľa epizódu nezaloží; nový výskyt je samostatná epizóda."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=100.0, last=120.0, profit=4.0, state="invalid"), META)])
        h.write([("A", "run1", _rec(since=555.0, last=115.0, profit=9.0), META)])   # malformed late: since > last
        assert _eps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid")]
        assert _opps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid")]
        h.write([("A", "run1", _rec(since=200.0, last=210.0, profit=7.0), META)])   # nový výskyt po uzavretí
        h.write([("A", "run1", _rec(since=100.0, last=115.0, profit=9.0), META)])   # late active replay starej
        assert _eps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid"), (200.0, 210.0, 7.0, 7.0, "active")]
        assert _opps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid"), (200.0, 210.0, 7.0, 7.0, "active")]
        old = h.episodes()["rows"][0]["episodes"]
        closed = next(e for e in old if e["since"] == 100.0)
        assert closed["state"] == "invalid" and closed["seen_count"] == 2
        assert [t["kind"] for t in closed["transitions"]] == ["appeared", "invalidated"]
        h.close()


def test_overlapping_late_interval_does_not_create_active_episode() -> None:
    """Uzavretá [100,120] + oneskorený aktívny [95,115]: intervaly sa prekrývajú, preto nesmie vzniknúť
    nová aktívna epizóda ani riadok v opps; uzavretá epizóda ostáva nezmenená."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=100.0, last=120.0, profit=4.0, state="invalid"), META)])
        h.write([("A", "run1", _rec(since=95.0, last=115.0, profit=9.0), META)])
        assert _eps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid")]
        assert _opps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid")]
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["seen_count"] == 2 and ep["state"] == "invalid"
        h.close()


def test_closed_coverage_is_immutable_and_new_since_starts_own_episode() -> None:
    """Uzavretá epizóda (100,[100,130]) nikdy nedostane neskoršie ceny: potvrdenie s alias since=106 a novším
    last=135 sa ignoruje úplne (bez seen_count ani snapshotu); ďalší výskyt existuje až od vlastného since=140."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=106.0, last=130.0, profit=6.0), META)])
        h.write([("A", "run1", _rec(since=106.0, last=130.0, profit=6.0, state="invalid"), META)])
        frozen = h.episodes()["rows"][0]["episodes"][0]
        assert frozen["seen_count"] == 3 and frozen["last_seen"] == 130.0 and frozen["profit"] == 6.0
        h.write([("A", "run1", _rec(since=106.0, last=135.0, profit=3.0, state="invalid",
                                    end_kind="expired"), META)])
        h.write([("A", "run1", _rec(since=100.0, last=135.0, profit=9.0), META)])
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid")]
        assert _opps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid")]
        ep = h.episode(frozen["id"])
        assert ep["seen_count"] == 3 and ep["latest"]["profit"] == 6.0
        h.write([("A", "run1", _rec(since=140.0, last=145.0, profit=2.0), META)])
        assert _eps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid"), (140.0, 145.0, 2.0, 2.0, "active")]
        assert _opps(h) == [(100.0, 130.0, 6.0, 6.0, "invalid"), (140.0, 145.0, 2.0, 2.0, "active")]
        h.close()


def test_equal_last_closed_target_ignores_active_and_terminal() -> None:
    """last == ep.last po uzavretí: aktívny ani terminálny záznam ku krytému/presnému uzavretému cieľu
    nič nezmení; nové since v tom istom čase je vlastný výskyt."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=100.0, last=120.0, profit=4.0, state="invalid"), META)])
        h.write([("A", "run1", _rec(since=100.0, last=120.0, profit=9.0), META)])
        h.write([("A", "run1", _rec(since=105.0, last=120.0, profit=8.0, state="invalid",
                                    end_kind="expired"), META)])
        assert _eps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid")]
        assert _opps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid")]
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["seen_count"] == 2 and [t["kind"] for t in ep["transitions"]] == ["appeared", "invalidated"]
        h.write([("A", "run1", _rec(since=120.0, last=120.0, profit=5.0), META)])
        assert _eps(h) == [(100.0, 120.0, 4.0, 4.0, "invalid"), (120.0, 120.0, 5.0, 5.0, "active")]
        h.close()


def test_old_epoch_active_does_not_join_new_active_or_closed() -> None:
    """Dva aktívne riadky tej istej identity nemôžu vzniknúť od producentov, ktorí zachovávajú active_since:
    posunutý since počas života epizódy patrí tej epizóde (a zapíše sa alias), nie novej epizóde. Neskorší
    aktívny replay starej epochy po uzavretí aktuálnej epizódy zostáva v starej epizóde bez reaktivácie."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=4.0), META)])
        h.write([("A", "run1", _rec(since=200.0, last=210.0, profit=7.0), META)])   # posun počas aktivity
        assert _eps(h) == [(100.0, 210.0, 7.0, 7.0, "active")]
        assert h._con.execute("SELECT alias_since FROM episode_aliases").fetchall() == [(200.0,)]
        h.write([("A", "run1", _rec(since=100.0, last=205.0, profit=9.0), META)])   # starý active, last pred ep.last
        assert _eps(h) == [(100.0, 210.0, 7.0, 7.0, "active")]
        h.write([("A", "run1", _rec(since=200.0, last=220.0, profit=7.0, state="invalid"), META)])
        h.write([("A", "run1", _rec(since=100.0, last=215.0, profit=9.0), META)])   # starý active po uzavretí
        assert _eps(h) == [(100.0, 220.0, 7.0, 7.0, "invalid")]
        assert _opps(h) == [(100.0, 220.0, 7.0, 7.0, "invalid")]
        h.close()


def test_blocked_heartbeat_shape_never_extends_closed_episode() -> None:
    """Heartbeat tvar (staré since, novší terminálny last) nesmie predĺžiť uzavretú epizódu ani nad jej
    ended; materiálna zmena s vlastným since zakladá samostatnú terminálnu epizódu."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=100.0, profit=5.0, state="invalid",
                                    end_kind="expired", reason="blocked:quote_stale"), META)])
        h.write([("A", "run1", _rec(since=100.0, last=110.0, profit=5.0, state="invalid",
                                    end_kind="expired", reason="blocked:quote_stale"), META)])
        assert _eps(h) == [(100.0, 100.0, 5.0, 5.0, "invalid")]
        assert all(last <= 100.0 for _s, last, _p, _b, _st in _eps(h))
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["seen_count"] == 1 and ep["ended_at"] == 100.0 and ep["last_seen"] == 100.0
        h.write([("A", "run1", _rec(since=110.0, last=110.0, profit=5.0, state="invalid",
                                    end_kind="rejected", reason="blocked:family_changed"), META)])
        assert _eps(h) == [(100.0, 100.0, 5.0, 5.0, "invalid"), (110.0, 110.0, 5.0, 5.0, "invalid")]
        assert _opps(h) == _eps(h)
        h.close()

def test_best_json_latest_matches_sql_both_projections() -> None:
    """latest_data JSON nesie výsledný MAX best (rovnaký ako SQL best v opps aj episodes), nie surový kandidát."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=4.0, best_profit=8.0), META)])
        h.write([("A", "run1", _rec(last=110.0, profit=5.0, best_profit=5.0), META)])
        ep = h.episode(h.episodes()["rows"][0]["episodes"][0]["id"])
        assert ep["best_profit"] == ep["latest"]["best_profit"] == 8.0
        assert h.page("A")[0]["best_profit"] == 8.0
        assert _eps(h)[0][3] == _opps(h)[0][3] == 8.0
        h.close()



def test_best_both_null_stays_null_both_projections() -> None:
    """best_profit None aj chýbajúci: fallback na profit (nikdy -1e9); skutočný obojstranný NULL
    (profit aj best_profit None) ostáva NULL na oboch projekciách."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=4.0, best_profit=None), META)])
        assert _eps(h)[0][3] == 4.0 and _opps(h)[0][3] == 4.0
        r = _rec(last=110.0, profit=5.0)
        del r["best_profit"]                       # úplne chýbajúce best_profit
        h.write([("A", "run1", r, META)])
        assert _eps(h) == [(100.0, 110.0, 5.0, 5.0, "active")]
        assert _opps(h) == [(100.0, 110.0, 5.0, 5.0, "active")]
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=None, best_profit=None), META)])
        h.write([("A", "run1", _rec(last=110.0, profit=None, best_profit=None), META)])
        assert _eps(h) == [(100.0, 110.0, None, None, "active")]
        assert _opps(h) == [(100.0, 110.0, None, None, "active")]
        assert h.episodes()["rows"][0]["episodes"][0]["best_profit"] is None
        h.close()


def test_best_zero_and_negatives_fallback_no_sentinel() -> None:
    """Fallback na profit pri chýbajúcom best_profit platí aj pre 0 a záporné hodnoty (žiadne -1e9)."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=0.0, best_profit=None), META)])
        assert _eps(h)[0][3] == 0.0 and _opps(h)[0][3] == 0.0
        h.write([("A", "run1", _rec(last=110.0, profit=-1.0, best_profit=None), META)])
        assert _eps(h)[0][3] == 0.0 and _opps(h)[0][3] == 0.0     # MAX(0, -1) cez fallback
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=-5.0, best_profit=None), META)])
        assert _eps(h)[0][3] == -5.0 and _opps(h)[0][3] == -5.0
        h.write([("A", "run1", _rec(last=110.0, profit=-3.0, best_profit=-10.0), META)])
        assert _eps(h)[0][3] == -5.0 and _opps(h)[0][3] == -5.0   # explicitný -10 neporazí -5
        h.write([("A", "run1", _rec(last=120.0, profit=-8.0, best_profit=-1.0), META)])
        assert _eps(h)[0][3] == -1.0 and _opps(h)[0][3] == -1.0
        assert h.episodes()["rows"][0]["episodes"][0]["best_profit"] == -1.0
        h.close()


def test_best_monotonic_explicit_and_fallback_on_disk_consistent() -> None:
    """MAX monotónnosť cez explicitné best aj fallback na profit; opps.best == episodes.best on-disk."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=4.0, best_profit=8.0), META)])
        h.write([("A", "run1", _rec(last=110.0, profit=5.0, best_profit=None), META)])
        assert _eps(h)[0][3] == 8.0 and _opps(h)[0][3] == 8.0     # fallback 5 < 8
        h.write([("A", "run1", _rec(last=120.0, profit=10.0, best_profit=6.0), META)])
        assert _eps(h)[0][3] == 8.0 and _opps(h)[0][3] == 8.0     # explicitný pokles ignorovaný
        h.write([("A", "run1", _rec(last=130.0, profit=12.0, best_profit=None), META)])
        assert _eps(h)[0][3] == 12.0 and _opps(h)[0][3] == 12.0   # fallback 12 prebíja
        assert h.episodes()["rows"][0]["episodes"][0]["best_profit"] == 12.0
        h.close()


def test_record_returns_own_write_result_despite_concurrent_skipped() -> None:
    """#8: cudzí nárast `skipped` počas `record()` nesmie zmeniť jeho výsledok (vracia výsledok vlastného write)."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        real_write = h.write

        def noisy(rows, *, batch_id=None):
            result = real_write(rows, batch_id=batch_id)
            h.skipped += 1        # simuluje súbežný cudzí disk-pause/error inej dávky
            return result

        h.write = noisy           # type: ignore[method-assign]
        assert h.record("inspector", "A", "run1", _rec(), META) is True
        h.write = real_write      # type: ignore[method-assign]
        assert h.page("A")
        h.close()


def run() -> None:
    test_parent_vector_single_canonical_row_both_projections()
    test_shifted_repeated_since_then_terminal_duplicate_retry()
    test_late_write_rejected_both_projections_and_restart_uses_canonical()
    test_late_terminal_closes_active_episode_at_its_last()
    test_canonical_json_since_and_pk()
    test_no_false_reactivation_of_old_closed_episode()
    test_overlapping_late_interval_does_not_create_active_episode()
    test_closed_coverage_is_immutable_and_new_since_starts_own_episode()
    test_equal_last_closed_target_ignores_active_and_terminal()
    test_old_epoch_active_does_not_join_new_active_or_closed()
    test_best_json_latest_matches_sql_both_projections()
    test_best_both_null_stays_null_both_projections()
    test_best_zero_and_negatives_fallback_no_sentinel()
    test_best_monotonic_explicit_and_fallback_on_disk_consistent()
    test_record_returns_own_write_result_despite_concurrent_skipped()
    test_blocked_heartbeat_shape_never_extends_closed_episode()
    print("inspector arb_history economic: OK")


if __name__ == "__main__":
    run()
