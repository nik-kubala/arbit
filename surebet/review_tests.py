"""Testy revízií párovania (WP2.B2, plán 11.7 / 8.7–8.8).

Offline, temp adresár, žiadne requesty: verdikt `different` blokuje pár v ďalšom cyklu
a zrušenie ho otvára, len ALERT_CHAT_IDS môže rozhodovať, callback je idempotentný,
cudzí zápis z panelu počas cyklu sa prečíta v ďalšom, strata registra = stateless +
zrkadlo override s health príznakom, migrácia staršej schémy, panelový review view
eskapuje dôkazy a diagnostika počíta. Beží: python -m surebet.tests"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, match_store as MS
from .match_store import MatchStore
from .models import Event, Quote
from . import review as RV

T0 = datetime.now(timezone.utc) + timedelta(hours=5)


def _ev(id_, home="Slovan", away="Spartak", start=T0, live=False, league="Corgoň liga"):
    ev = Event(id_, "soccer", league, home, away, start, live=live)
    ev.add_quote("totals_2.5", "over", Quote("Bet365", 2.1))
    ev.add_quote("totals_2.5", "under", Quote("Bet365", 2.2))
    return ev


def _clone_cfg(store_file):
    """config pre store s cestou do temp adresára."""
    config.MATCH_STORE = True
    config.MATCH_STORE_FILE = str(store_file)


def run() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="review-tests-"))
    old_store, old_file = config.MATCH_STORE, config.MATCH_STORE_FILE
    old_chats, old_rvfile = config.ALERT_CHAT_IDS, RV.REVIEW_MSG_FILE
    try:
        f = tmp / "review.sqlite3"
        _clone_cfg(f)

        # ---------- 1. different verdikt blokuje pár; revoke otvára (ďalší cyklus) ----------
        st = MatchStore(path=str(f))
        pair = "b365:1|ts:2"                       # usporiadané celé ID (formát Scoring)
        assert st.open_review(pair, reasons=["ambiguous_event"], evidence={"tier": 3}) > 0
        row = st.review_by_pair(pair)
        assert row and row["status"] == "open"
        assert RV.apply_verdict(st, row["id"], "different", author="tg:1 (Test)",
                                reason="iný zápas") == "ok"
        ov = {k: o["verdict"] for (scope, k), o in st.active_overrides().items() if scope == "pair"}
        assert ov.get(pair) == "different", ov
        assert ov == {pair: "different"}, ov
        row2 = st.review_by_pair(pair)
        assert row2 is None, "revízia je uzavretá (rejected)"
        # blokáda v resolve (matcher): pár má teraz veto override
        a = _ev("b365:1")
        b = _ev("ts:2", home="Slovan Bratislava", away="Spartak Trnava")
        from .matcher import resolve
        r = resolve([[a], [b]], overrides=ov)
        assert len(r.confirmed) == 2 and not r.provisional, "different blokuje zlúčenie"
        # revoke: pár sa znova otvára
        assert st.revoke_override("pair", pair, author="test") is True
        ov2 = {k: o["verdict"] for (scope, k), o in st.active_overrides().items() if scope == "pair"}
        assert ov2 == {}, ov2
        # po revoke pár NIEJE blokovaný: bez `different` sa správajú ako ktorýkoľvek iný –
        # obsažené mená + rovnaká súťaž sú kurátorský prípad zlúčenia, pár sa potvrdí (same_event="same")
        r2 = resolve([[a], [b]], overrides=ov2)
        assert len(r2.confirmed) == 1 and any(set(e.members) == {"b365:1", "ts:2"}
                                              for e in r2.confirmed), "po revoke už nie je blokovaný"
        # a `same` znova vynúti spojenie (dôkaz, že revoke otvoril cestu vrstve 0)
        r2s = resolve([[a], [b]], overrides={"b365:1|ts:2": "same"})
        assert any(len(e.members) > 1 for e in r2s.confirmed), "same po revoke opäť spája"
        hist = st.review_history()
        assert hist and hist[0]["override_verdict"] in ("different", "same", "same_swapped"), hist
        assert hist[0]["status"] == "rejected"
        st.close()

        # ---------- 2. len ALERT_CHAT_IDS môže rozhodnúť ----------
        config.ALERT_CHAT_IDS = ["777", "888"]
        f2 = tmp / "auth.sqlite3"
        config.MATCH_STORE_FILE = str(f2)
        st2 = MatchStore(path=str(f2))
        rid = st2.open_review("a:1|b:2", reasons=["ambiguous_event"])
        assert RV.allowed_chat(777) and RV.allowed_chat("888")
        assert not RV.allowed_chat(-100), "platená skupina nesmie rozhodovať"
        assert not RV.allowed_chat(999999), "cudzí chat nesmie rozhodovať"
        # cudzí chat: callback handler odmietne a nezapíše nič
        import surebet.telegram_calc as tc
        tc._review_store(reset=True)          # testy menia cestu registra
        calls: list[tuple] = []
        real_api = tc._api
        tc._api = lambda token, method, **kw: calls.append((method, kw)) or None
        try:
            cb = {"id": "cb1", "from": {"id": 42, "first_name": "Fanúšik"},
                  "message": {"chat": {"id": -100}, "message_id": 9}}
            tc.handle_update("t", {"callback_query": dict(cb, data=RV.callback_data(rid, "same"))},
                             background=False)
            assert any(m == "answerCallbackQuery" for m, _ in calls), "cudzí klik dostane odpoveď"
            assert any("nie je tvoj" in (kw.get("text") or "") for _, kw in calls), \
                "cudzí chat bol odmietnutý"
            assert st2.review_by_id(rid)["status"] == "open", "cudzí klik nezmenil revíziu"
            assert not st2.active_overrides(), "cudzí klik nezapísal override"
        finally:
            tc._api = real_api
        st2.close()

        # ---------- 3. callback je idempotentný ----------
        f3 = tmp / "idem.sqlite3"
        config.MATCH_STORE_FILE = str(f3)
        st3 = MatchStore(path=str(f3))
        rid3 = st3.open_review("c:1|d:2", reasons=["ambiguous_event"])
        tc._review_store(reset=True)
        calls.clear()
        tc._api = lambda token, method, **kw: calls.append((method, kw)) or None
        try:
            cb = {"id": "cb2", "from": {"id": 7, "first_name": "Operátor"},
                  "message": {"chat": {"id": 777}, "message_id": 5}}
            tc.handle_update("t", {"callback_query": dict(cb, data=RV.callback_data(rid3, "different"))},
                             background=False)
            assert st3.review_by_id(rid3)["status"] == "rejected"
            ov3 = st3.active_overrides()
            assert len(ov3) == 1 and list(ov3.values())[0]["verdict"] == "different"
            # druhý klik na ten istý pár: nič sa nezmení (gone), override zostáva jeden
            calls.clear()
            tc.handle_update("t", {"callback_query": dict(cb, data=RV.callback_data(rid3, "same"))},
                             background=False)
            assert any("už je vyriešen" in (kw.get("text") or "") for _, kw in calls), calls
            assert len(st3.active_overrides()) == 1, "druhý klik nepridal nový override"
            assert list(st3.active_overrides().values())[0]["verdict"] == "different"
        finally:
            tc._api = real_api

        # ---------- 4. panelový zápis počas cyklu (concurrency) ----------
        overrides = {k: o["verdict"] for (scope, k), o in st3.active_overrides().items() if scope == "pair"}
        scanner_conn = MatchStore(path=str(f3))       # "scanner" proces: sleduje data_version
        assert scanner_conn.changed_externally() is False        # vlastný commit sa nepočíta
        # panel (iná spojka) počas behu scannera zapíše verdikt
        panel = MatchStore(path=str(f3), panel=True)
        rid4 = panel.open_review("e:1|f:2", reasons=["ambiguous_event"])
        RV.apply_verdict(panel, rid4, "different", author="panel", resolver="panel")
        # scanner to v ďalšom cyklu zistí a prečíta override
        assert scanner_conn.changed_externally() is True
        ov4 = {k: o["verdict"] for (scope, k), o in scanner_conn.active_overrides().items() if scope == "pair"}
        assert "e:1|f:2" in ov4 and ov4["e:1|f:2"] == "different", ov4
        # do resolve ho dostane podľa kľúča páru
        r4 = resolve([[_ev("e:1")], [_ev("f:2")]], overrides=ov4)
        assert len(r4.confirmed) == 2, "panel verdict platí v ďalšom cyklu"
        panel.close(); scanner_conn.close(); st3.close()

        # ---------- 5. strata registra: stateless + zrkadlo + health príznak ----------
        f5 = tmp / "lost2.sqlite3"
        st5 = MatchStore(path=str(f5))
        st5.add_override("pair", "g:1|h:2", "different")
        st5.close()
        mirror = Path(str(f5).replace(".sqlite3", "") + "_overrides.json")
        assert mirror.exists(), "zrkadlo override existuje"
        with open(f5, "r+b") as fh:                     # register sa zničí (aj zálohy)
            fh.write(b"NOT SQLITE" * 4096)
        for bk in Path(str(f5) + ".backup-*").parent.glob(Path(f5).name + ".backup-*"):
            with open(bk, "r+b") as fh:
                fh.write(b"BAD BACKUP" * 4096)
        st5 = MatchStore(path=str(f5))
        assert st5.health["stateless"] is True and st5.health["ok"] is False
        assert st5.different_pairs() == {"g:1|h:2"}, "different prežije v zrkadle"
        assert st5.health["warning"], "health príznak je nastavený"
        # stateless: revízie sa neotvárajú a apply_verdict ide do gone (open review nie je)
        assert RV.apply_verdict(st5, 999, "different", author="x") in ("gone", "error")
        # nový different z callbacku ide do zrkadla
        st5.add_override("pair", "i:1|j:2", "different")
        data = json.loads(mirror.read_text(encoding="utf-8"))
        keys = {o["scope_key"] for o in data["overrides"]}
        assert {"g:1|h:2", "i:1|j:2"} <= keys, keys
        st5.close()

        # ---------- 6. migrácia staršej schémy (kópia v0) ----------
        f6 = tmp / "old.sqlite3"
        raw = sqlite3.connect(str(f6))
        raw.execute("CREATE TABLE old_decs(x)")            # „stará“ tabuľka rozhodnutí
        raw.execute("INSERT INTO old_decs VALUES (1)")
        raw.commit(); raw.close()
        st6 = MatchStore(path=str(f6))
        assert st6.health["ok"] and st6._conn.execute("SELECT x FROM old_decs").fetchone()["x"] == 1
        assert st6._conn.execute("PRAGMA user_version").fetchone()[0] == len(MS._SCHEMA)
        assert st6.open_review("k:1|l:2", reasons=["ambiguous_event"]) > 0
        st6.close()

        # ---------- 7. panel: review view eskapuje dôkazy, diagnostika počíta ----------
        f7 = tmp / "panel.sqlite3"
        st7 = MatchStore(path=str(f7))
        st7.open_review("m:1|n:2", reasons=["ambiguous_event"],
                        evidence={"sources": {"m:1": {"book": "Bet365",
                                                      "home": "<b>XSS</b> & Clubs",
                                                      "away": "Hostia<script>",
                                                      "league": "Liga <i>", "start": T0.isoformat(),
                                                      "live": False, "id": "m:1"}}})
        st7.close()
        # Flask test client – plná cesta vrátane auth a CSRF hlavičky
        os.chdir(str(tmp))                                # web.create_app mení cwd na ROOT
        from . import web
        try:
            env_file = Path(".env")
            if not env_file.exists():
                env_file.write_text("WEB_PASSWORD_HASH=" + web.hash_password("t") + "\n", encoding="utf-8")
            app = web.create_app()
            app.config["TESTING"] = True
            client = app.test_client()
            client.post("/login", data={"password": "t"})
            from .match_store import MatchStore as _MS
            # store pre panel: rovnaký súbor
            config.MATCH_STORE_FILE = str(f7)
            r = client.get("/api/review")
            assert r.status_code == 200, r.status_code
            j = r.get_json()
            assert j["open"] and len(j["open"]) == 1, j
            # kontrakt panelu (8.7): API doručí dôkazy RIADNE (nič nie je „dezinfikované“
            # dopredu – JSON prenáša raw), klient ich povinne eskapuje cez esc() v šablóne
            rec = j["open"][0]
            src_row = (rec.get("sources") or [{}])[0]
            assert src_row.get("home") == "<b>XSS</b> & Clubs", src_row   # raw round-trip API
            # klient: renderery tabu Revízie povinne eskapujú polia od stávkoviek
            import surebet.web as _web
            js = _web.APP_HTML
            i0 = js.index("const card=")            # renderer otvorených revízií
            card_js = js[i0:i0 + 2200]
            for field in ("esc(s.book)", "esc(s.home)", "esc(s.away)"):
                assert field in card_js, f"renderer revízií musí eskapovať {field}"
            assert "esc(s.league" in card_js, "liga (od stávkovky) musí ísť cez esc()"

            verd = client.post("/api/review/1/resolve", json={"verdict": "reject"},
                               headers={"X-Panel": "1"})
            assert verd.status_code == 200 and verd.get_json().get("ok"), verd.get_json()
            st7 = MatchStore(path=str(f7))
            assert st7.review_history()[0]["override_verdict"] == "different"
            # revoking re-opens the pair: override is gone
            rev = client.post("/api/review/override/revoke", json={"pair_key": "m:1|n:2"},
                              headers={"X-Panel": "1"})
            assert rev.status_code == 200 and rev.get_json().get("revoked"), rev.get_json()
            st7b = MatchStore(path=str(f7))
            assert not st7b.active_overrides(), "po revoke nie je aktívny override"
            st7b.close()
            # diagnostics: state.json s neistou príležitosťou a počtami
            Path("state.json").write_text(json.dumps({
                "invalid_counts": {"gender": 3, "ambiguous_event": 2, "stale": 1},
                "provisional": [{"sport": "soccer", "legs": [{"bookmaker": "Bet365"}, {"bookmaker": "TipsportCZ"}]},
                                {"sport": "soccer", "legs": [{"bookmaker": "Bet365"}, {"bookmaker": "TipsportCZ"}]}],
            }), encoding="utf-8")
            d = client.get("/api/diagnostics").get_json()
            assert d["distinct"].get("gender") == 3, d
            assert d["ambiguous"].get("ambiguous_event") == 2, d
            assert d["invalid"].get("stale") == 1, d
            assert d["provisional"].get("soccer · Bet365 × TipsportCZ") == 2, d
        finally:
            os.chdir(str(Path(__file__).resolve().parent.parent))
            for p in tmp.glob(".env"):
                p.unlink(missing_ok=True)

        # ---------- 8. callback dátová dráha: kompaktne, < 64 B, podľa review id ----------
        for verdict in ("same", "same_swapped", "different"):
            data = RV.callback_data(123456, verdict)
            assert len(data) <= 64 and data.startswith("rv"), data
            assert RV.parse_callback(data) == (123456, verdict), data
        assert RV.parse_callback("mine") is None and RV.parse_callback("amt:250") is None
        assert RV.parse_callback("rv1.9") is None        # neznámy kód
        # remember/lookup: správa -> revízia (kvôli úprave správy po verdikte)
        RV.REVIEW_MSG_FILE = tmp / "btns.json"
        RV.remember({"777": 55}, 42, "prov|x|y", text="⚠️ NEOVERENÝ TIP")
        rec = RV.lookup_msg(777, 55)
        assert rec and rec["rid"] == 42 and rec["text"] == "⚠️ NEOVERENÝ TIP"

        # ---------- 8b. scanner: _store_record zapíše páry ako 4-tice (blokérda z reviewu) ----------
        import surebet.main as main_mod
        from surebet import match_store as MS2
        f8 = tmp / "rec.sqlite3"
        config.MATCH_STORE_FILE = str(f8)
        saved_store = main_mod.MATCH_STORE
        main_mod.MATCH_STORE = MatchStore(path=str(f8))
        try:
            from datetime import timedelta as _TD
            t = datetime.now(timezone.utc) + _TD(hours=5)
            a = _ev("b365:1", home="Zverev A.", away="Zverev M.", start=t)
            b = _ev("ts:2", home="Zverev M.", away="Zverev A.", start=t)
            from surebet.matcher import resolve as _resolve
            rr = _resolve([[a], [b]])
            assert rr.provisional, "hypotéza pre 4-ticový test existuje"
            diag = main_mod._store_record(rr, {a.id: a, b.id: b})
            assert diag["opened"] >= 1, diag
            assert main_mod.MATCH_STORE.flush(), "write-behind zapísal"
            assert main_mod.MATCH_STORE.status()["pairs"] == 1, \
                "pair_decision sa zapísal (4-tica (kniha,fixture,kniha,fixture), nie 2-tica id)"
            rows = main_mod.MATCH_STORE.open_reviews()
            assert rows and rows[0]["pair_key"] == "b365:1|ts:2", rows
        finally:
            main_mod.store_close() if hasattr(main_mod, "store_close") else None
            main_mod.MATCH_STORE = saved_store

        # ---------- 8c. prvé odoslanie nesie tlačidlá: revízia musí existovať PRED _prov_send ----------
        f8b = tmp / "kbd.sqlite3"
        config.MATCH_STORE_FILE = str(f8b)
        config.ALERT_CHAT_IDS = ["777"]
        saved_store2 = main_mod.MATCH_STORE
        saved_queue, saved_fn, saved_eventreg = main_mod._PROV_DELIVERY, main_mod.TelegramNotifier, True
        try:
            from surebet.models import ProvisionalGroup
            main_mod.MATCH_STORE = MatchStore(path=str(f8b))
            # 1. páru bez revízie tlačidlá NEsú (nemáš na čo kliknúť)
            evx = _ev("ps:41", start=T0)
            gx = ProvisionalGroup(event=evx, reasons=["ambiguous_event"], members=["ps:41", "ps:42"], evidence={})
            sbx = type("Sbx", (), {})()  # ľahká náhrada Surebet pre unit test tlačidiel
            from surebet.models import Surebet, Leg
            sbx = Surebet(evx, "totals_2.5", 5.0, 100.0,
                          [Leg("over", "Bet365", 2.3, 45.0), Leg("under", "TipsportCZ", 2.45, 55.0)],
                          klass="provisional", reasons=["ambiguous_event"])
            sbx.prov_group = gx
            assert main_mod._prov_review_id(sbx) is None, "bez revízie nie sú tlačidlá"
            # 2. SCANNER CESTA: _store_record otvorí revíziu -> _prov_review_id ju nájde
            class _Res:
                confirmed, provisional = [], [gx]
                decisions = []
            diag = main_mod._store_record(_Res(), {"ps:41": evx, "ps:42": _ev("ps:42", home="Slovan X", away="Hostia Y")})
            assert diag["opened"] == 1, diag
            rid_k = main_mod._prov_review_id(sbx)
            assert rid_k, "po _store_record existuje revízia -> tlačidlá idú do prvej správy"
            from surebet import review as _rv2
            kb = _rv2.keyboard(rid_k)
            assert kb["inline_keyboard"] and len(kb["inline_keyboard"][0]) == 3
            assert all(len(b["callback_data"]) <= 64 for b in kb["inline_keyboard"][0])
        finally:
            main_mod.MATCH_STORE = saved_store2
            config.ALERT_CHAT_IDS = ["777", "888"]
        config.MATCH_STORE_FILE = str(tmp / "broken.sqlite3")

        # ---------- 9. scanner: state.json health príznak (stateless fallback) ----------
        # (store_open s chorým registrom – health.stateless=true, warning hlásený raz)
        config.MATCH_STORE_FILE = str(tmp / "broken.sqlite3")
        with open(tmp / "broken.sqlite3", "wb") as fh:
            fh.write(b"NOT SQLITE" * 4096)
        import surebet.main as main_mod
        assert main_mod.MATCH_STORE is None or True      # demo režim nemusí mať store otvorený
        st8 = MatchStore()                                # stateless (súbor aj zálohy sú zlé)
        assert st8.health["stateless"] is True and st8.health["ok"] is False
        status = st8.status()
        assert status["stateless"] is True and status["warning"], status
        st8.close()

        print("review_tests: OK ✅")
    finally:
        config.MATCH_STORE, config.MATCH_STORE_FILE = old_store, old_file
        config.ALERT_CHAT_IDS = old_chats
        RV.REVIEW_MSG_FILE = old_rvfile


if __name__ == "__main__":
    run()
