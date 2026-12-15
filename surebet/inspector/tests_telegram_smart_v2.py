"""Offline unittest suite pre Smart Telegram v2 (`telegram_policy.py` + `telegram_alerts.py`).

Čisté testy `telegram_policy` (validácia, atomické úložisko, DST Bratislava, párové
riziko, storno poradie, celoeurová cent-floor matematika BUG-11) bežia na stdlib-only
Python 3.11–3.15 bez externých balíkov. Plné integračné testy `TelegramAlerter` bežia
na Python 3.13/3.15 (100 % mockovaný transport, nulová reálna sieť, nulové tajomstvá).
"""
from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from . import telegram_policy as tp

try:
    from . import telegram_alerts as tg
    from .telegram_alerts import TelegramAlerter, format_alert, format_daily_limit_notice
    _HAS_ALERTS = True
except ModuleNotFoundError as _exc:
    if _exc.name != "requests":
        raise
    tg = None
    TelegramAlerter = format_alert = format_daily_limit_notice = None
    _HAS_ALERTS = False

# 2027-01-15 09:00:00 CET (Europe/Bratislava) — vnútri aktívneho okna 08:00–22:00.
NOW = 1_800_000_000.0
TOKEN = "2" * 9 + ":" + "b" * 32
CHAT = "987654"


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


class _Resp:
    status = 200

    def __init__(self, body: bytes = b'{"ok":true,"result":{"message_id":99}}'):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self._body


class _FakeHTTP:
    def __init__(self, *, fail: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        if self.fail:
            raise RuntimeError(f"mock transport failure {TOKEN} chat={CHAT}")
        return _Resp()


def _r18_row(
    now: float = NOW,
    *,
    key: str = "opp-r18",
    group_key: str | None = None,
    books: tuple[str, ...] = ("Synottip", "FortunaSK"),
    prices: tuple[float, ...] = (2.05, 2.05),
    roi: float = 2.50,
    until_offset: float = 20.0,
    completed_ago: float = 4.0,
    cat_ago: float = 2.0,
    settlement_tiers: dict | None = None,
    return_info: dict | None = None,
    manual: bool = False,
) -> dict:
    n = len(books)
    outcomes = ("home", "away") if n == 2 else ("home", "draw", "away")
    # Vypočítaj orientačné alokačné vklady (spolu ~25 €).
    inv = [1.0 / p for p in prices]
    inv_sum = sum(inv)
    alloc_stakes = [round(25.0 * w / inv_sum, 2) for w in inv]
    total_alloc = round(sum(alloc_stakes), 2)

    legs = []
    alloc_legs = []
    reval_legs = []
    for i, (bk, pr, st, oc) in enumerate(zip(books, prices, alloc_stakes, outcomes)):
        fid = f"fix-{i}"
        mid = f"mkt-{i}"
        sid = f"sel-{i}"
        legs.append({
            "bookmaker": bk,
            "source": "prematch",
            "fixture": fid,
            "market_id": mid,
            "selection_id": sid,
            "outcome": oc,
            "price": pr,
            "stake": None if manual else st,
            "event_name": "Slovan – Trnava",
            "market_name": "Počet gólov 2.5" if n == 2 else "Výsledok zápasu",
            "selection_name": ("Nad 2.5" if i == 0 else "Pod 2.5") if n == 2 else oc,
        })
        alloc_legs.append({
            "bookmaker": bk,
            "fixture": fid,
            "market_id": mid,
            "selection_id": sid,
            "price": pr,
            "stake": st,
        })
        reval_legs.append({
            "bookmaker": bk,
            "fixture_id": fid,
            "market_id": mid,
            "selection_id": sid,
            "price": pr,
            "confirmed_at": now - cat_ago,
            "quote_updated_at": now - 30.0,
        })

    tiers = settlement_tiers if settlement_tiers is not None else {
        "completed": "verified",
        "postponement": "different" if manual else "verified",
    }

    row: dict = {
        "key": key,
        "live": False,
        "state": "active",
        "identity_verified": True,
        "identity_provisional": False,
        "identity_valid_until": now + 3600.0,
        "settlement": "unverified" if manual else "verified",
        "klass": "confirmed",
        "settlement_status": "unknown" if manual else "compatible",
        "settlement_tiers": tiers,
        "pending_recheck": False,
        "profit": roi,
        "confirmed_profit": None if manual else roi,
        "stake": None if manual else total_alloc,
        "budget": total_alloc,
        "actionable": not manual,
        "actionable_until": None if manual else (now + until_offset),
        "manual_review_until": (now + until_offset) if manual else None,
        "market": "totals_2.5" if n == 2 else "h2h",
        "label": "Počet gólov 2.5" if n == 2 else "1X2",
        "active_since": now - 60.0,
        "first_seen": now - 60.0,
        "event": {
            "sport": "soccer",
            "league": "Niké liga",
            "home": "Slovan Bratislava",
            "away": "Spartak Trnava",
            "start": now + 86400.0,
            "live": False,
        },
        "legs": legs,
        "allocation": None if manual else {
            "valid": True,
            "guarantee_safe": True,
            "profit_pct": roi,
            "total_stake": total_alloc,
            "legs": alloc_legs,
        },
        "revalidation": {
            "status": "estimated" if manual else "confirmed",
            "guarantee_verified": not manual,
            "quotes_fresh": True,
            "force_fresh": True,
            "episode_since": now - 60.0,
            "confirmed_profit": None if manual else roi,
            "estimated_profit": roi if manual else None,
            "requested_at": now - completed_ago - 1.0,
            "completed_at": now - completed_ago,
            "legs": reval_legs,
            **({
                "allocation": {
                    "valid": True,
                    "preliminary": True,
                    "guarantee_safe": False,
                    "payout_basis": "market_outcomes",
                    "states": [{"state": "over", "payout": 25.62}],
                    "profit_pct": roi,
                    "total_stake": total_alloc,
                    "legs": alloc_legs,
                }
            } if manual else {}),
        },
    }
    if group_key is not None:
        row["group_key"] = group_key
    if return_info is not None:
        row["return_info"] = return_info
    return row


class TelegramPolicyConfigTests(unittest.TestCase):
    def test_defaults_and_partial_patch_validation(self) -> None:
        cfg = tp.validate_telegram_config({})
        self.assertEqual(cfg, tp.DEFAULT_TELEGRAM_CONFIG)
        self.assertEqual(len(cfg), 17)
        self.assertTrue(cfg["quiet_hours_enabled"])
        self.assertEqual(cfg["active_hours_start"], "08:00")
        self.assertEqual(cfg["active_hours_end"], "22:00")
        self.assertTrue(cfg["two_leg_only"])
        self.assertTrue(cfg["block_high_risk_pairs"])
        self.assertEqual(cfg["blocked_pairs"], ["Stake × Synottip"])
        self.assertEqual(cfg["min_ttl_sec"], 5.0)
        self.assertEqual(cfg["return_dedup_cooldown_sec"], 3600)
        self.assertEqual(cfg["roi_jump_delta_pct"], 3.0)
        self.assertEqual(cfg["digest_morning_time"], "08:05")
        self.assertEqual(cfg["digest_evening_time"], "21:55")

        patched = tp.validate_telegram_config(
            {"quiet_hours_enabled": False, "blocked_pairs": ["SYNOTtip x stake", "fortuna / tipos"]},
            base=cfg,
        )
        self.assertFalse(patched["quiet_hours_enabled"])
        self.assertEqual(patched["blocked_pairs"], ["FortunaSK × Tipos", "Stake × Synottip"])
        # Neovplyvnené polia ostali zachované.
        self.assertEqual(patched["active_hours_start"], "08:00")
        self.assertEqual(patched["min_ttl_sec"], 5.0)

    def test_rejects_secret_unknown_and_invalid_values(self) -> None:
        for secret_key in (
            "token", "bot_token", "TELEGRAM_BOT_TOKEN", "chat_id",
            "password", "secret", "bearer_token", "api_key", "cookie",
        ):
            with self.assertRaises(ValueError, msg=secret_key):
                tp.validate_telegram_config({secret_key: "x"})

        with self.assertRaises(ValueError):
            tp.validate_telegram_config({"unknown_flag": True})

        bad_cases = [
            {"alerts_enabled": 1},
            {"quiet_hours_enabled": "true"},
            {"active_hours_start": "8:00"},
            {"active_hours_start": "24:00"},
            {"active_hours_start": "22:00", "active_hours_end": "22:00"},
            {"digest_morning_time": "21:55", "digest_evening_time": "21:55"},
            {"min_ttl_sec": True},
            {"min_ttl_sec": -0.1},
            {"min_ttl_sec": 61.0},
            {"min_ttl_sec": float("nan")},
            {"min_ttl_sec": float("inf")},
            {"return_dedup_cooldown_sec": True},
            {"return_dedup_cooldown_sec": 3600.5},
            {"return_dedup_cooldown_sec": -1},
            {"return_dedup_cooldown_sec": 90000},
            {"roi_jump_delta_pct": -1.0},
            {"roi_jump_delta_pct": 51.0},
            {"roi_jump_delta_pct": float("nan")},
            {"blocked_pairs": "Stake × Synottip"},
            {"blocked_pairs": ["FortunaSK × FortunaSK"]},
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError, msg=repr(bad)):
                tp.validate_telegram_config(bad)

        # Rovnaký čas ráno/večer je povolený, ak je aspoň jeden slot vypnutý.
        ok_one = tp.validate_telegram_config({
            "digest_morning_enabled": False,
            "digest_morning_time": "21:55",
            "digest_evening_time": "21:55",
        })
        self.assertFalse(ok_one["digest_morning_enabled"])

    def test_config_store_atomic_persistence_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg_path = Path(d) / "telegram_config.json"
            store = tp.TelegramConfigStore(cfg_path, env_defaults={"roi_jump_delta_pct": 4.0})
            self.assertEqual(store.get()["roi_jump_delta_pct"], 4.0)
            self.assertFalse(cfg_path.exists())

            updated = store.update({"quiet_hours_enabled": False, "min_ttl_sec": 7.5})
            self.assertFalse(updated["quiet_hours_enabled"])
            self.assertEqual(updated["min_ttl_sec"], 7.5)
            self.assertTrue(cfg_path.exists())
            mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
            self.assertEqual(mode, 0o600)

            # Neplatný update nesmie zmeniť pamäť ani súbor.
            raw_before = cfg_path.read_text(encoding="utf-8")
            with self.assertRaises(ValueError):
                store.update({"token": "secret"})
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), raw_before)
            self.assertFalse(store.get()["quiet_hours_enabled"])

            # Reštart načíta uloženú konfiguráciu.
            reloaded = tp.TelegramConfigStore(cfg_path)
            self.assertFalse(reloaded.get()["quiet_hours_enabled"])
            self.assertEqual(reloaded.get()["min_ttl_sec"], 7.5)
            self.assertEqual(reloaded.get()["roi_jump_delta_pct"], 4.0)

            # Poškodený súbor bezpečne spadne na predvoľby.
            cfg_path.write_text("{broken json", encoding="utf-8")
            fallback = tp.TelegramConfigStore(cfg_path)
            self.assertTrue(fallback.get()["quiet_hours_enabled"])
            self.assertEqual(fallback.get()["min_ttl_sec"], 5.0)


class TelegramPolicyDSTAndMathTests(unittest.TestCase):
    def test_dst_spring_forward_and_fall_back_bratislava(self) -> None:
        # Jarný posun 2026-03-29 (02:00 CET -> 03:00 CEST, UTC+2).
        self.assertEqual(tp.in_active_hours(_utc(2026, 3, 29, 5, 59, 59), "08:00", "22:00"), (False, "07:59"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 3, 29, 6, 0, 0), "08:00", "22:00"), (True, "08:00"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 3, 29, 19, 59, 59), "08:00", "22:00"), (True, "21:59"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 3, 29, 20, 0, 0), "08:00", "22:00"), (False, "22:00"))

        # Jesenný posun 2026-10-25 (03:00 CEST -> 02:00 CET, UTC+1).
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 6, 59, 59), "08:00", "22:00"), (False, "07:59"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 7, 0, 0), "08:00", "22:00"), (True, "08:00"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 20, 59, 59), "08:00", "22:00"), (True, "21:59"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 21, 0, 0), "08:00", "22:00"), (False, "22:00"))

        # Nočné okno 22:00–02:30 cez duplicitnú hodinu 02:00–03:00 (fold=0 aj fold=1).
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 0, 15, 0), "22:00", "02:30"), (True, "02:15"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 0, 45, 0), "22:00", "02:30"), (False, "02:45"))
        self.assertEqual(tp.in_active_hours(_utc(2026, 10, 25, 1, 15, 0), "22:00", "02:30"), (True, "02:15"))

    def test_high_risk_pair_blocking_and_aliases(self) -> None:
        # Predvolene blokuje Stake × SYNOTtip pod akýmkoľvek aliasom.
        for a, b in (("Stake", "Synottip"), ("SYNOTtip", "stake.com"), ("Synot Tip", "Stake")):
            blk = tp.evaluate_pair_block([{"bookmaker": a}, {"bookmaker": b}])
            self.assertIsNotNone(blk, (a, b))
            self.assertEqual(blk["pair"], "Stake × Synottip")

        # Fortuna × SYNOTtip (Fortuna má online storno) a syntetické BookA × BookB prejdú.
        self.assertIsNone(tp.evaluate_pair_block([{"bookmaker": "FortunaSK"}, {"bookmaker": "Synottip"}]))
        self.assertIsNone(tp.evaluate_pair_block([{"bookmaker": "BookA"}, {"bookmaker": "BookB"}]))

        # Vypnutie blokovania v Telegram configu povolí Stake × Synottip (ak ho neblokuje exec_policy).
        open_cfg = tp.validate_telegram_config({"block_high_risk_pairs": False, "blocked_pairs": []})
        self.assertIsNone(tp.evaluate_pair_block([{"bookmaker": "Stake"}, {"bookmaker": "Synottip"}], open_cfg))

        # Ak však exec_policy (Konzervatívny profil) blokuje pár, blok sa zachová.
        cons = {"double_no_storno_action": "block", "blocked_pairs": ["Stake × Synottip"]}
        self.assertIsNotNone(
            tp.evaluate_pair_block([{"bookmaker": "Stake"}, {"bookmaker": "Synottip"}], open_cfg, exec_policy=cons)
        )

    def test_storno_order_and_postponement_windows(self) -> None:
        legs = [
            {"bookmaker": "Stake"},
            {"bookmaker": "Synottip"},
            {"bookmaker": "TipsportSK"},
            {"bookmaker": "Tipos"},
            {"bookmaker": "NikeSK"},
            {"bookmaker": "FortunaSK"},
        ]
        ordered = tp.order_legs_by_storno(legs)
        self.assertEqual(
            [s["bookmaker"] for s in ordered],
            ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake"],
        )
        seq = tp.format_storno_sequence(tp.order_legs_by_storno([
            {"bookmaker": "Synottip"},
            {"bookmaker": "FortunaSK"},
        ]))
        self.assertEqual(seq, "1. Fortuna (storno 10m) → 2. SYNOTtip (tel.)")

        postp = tp.format_postponement_windows([{"bookmaker": "FortunaSK"}, {"bookmaker": "Tipos"}])
        self.assertEqual(postp, "Fortuna: D+1 vs Tipos: D+2")

    def test_whole_euro_exact_cent_floor_and_bug11_zero_illusion(self) -> None:
        # 1. Nepárny limit 25 € / noha 15 € pri 2.05 / 2.05: 12 + 12 = 24 € (+0.60 €), NIE 12 + 13 = 25 € (strata!).
        plan = tp.compute_whole_euro_plan([2.05, 2.05], {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
        self.assertIsNotNone(plan)
        self.assertTrue(plan["feasible"] and plan["profitable"])
        self.assertEqual(plan["stakes_eur"], [12, 12])
        self.assertEqual(plan["total_eur"], 24)
        self.assertEqual(plan["worst_payout_cents"], 2460)
        self.assertEqual(plan["worst_net_cents"], 60)
        self.assertEqual(plan["worst_net_str"], "+0.60")
        self.assertEqual(plan["roi_pct_str"], "2.50")

        # 2. Asymetrické kurzy 1.65 / 2.85: globálne optimum je 12 € + 7 € = 19 € (+0.80 €, +4.21 %),
        # čo poráža aj naivné 15 € + 9 € = 24 € (+0.75 €).
        plan_asym = tp.compute_whole_euro_plan([1.65, 2.85], {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
        self.assertTrue(plan_asym["profitable"])
        self.assertEqual(plan_asym["stakes_eur"], [12, 7])
        self.assertLessEqual(max(plan_asym["stakes_eur"]), 15)
        self.assertLessEqual(plan_asym["total_eur"], 25)
        self.assertEqual(plan_asym["worst_payout_cents"], 1980)
        self.assertEqual(plan_asym["worst_net_cents"], 80)
        self.assertEqual(plan_asym["worst_net_str"], "+0.80")
        self.assertEqual(plan_asym["roi_pct_str"], "4.21")

        # 2b. Strop 15 € na nohu reálne obmedzí nohu: 1.40 / 4.20 -> [15, 5] (+1.00 €) vs bez stropu [18, 6] (+1.20 €).
        plan_capped = tp.compute_whole_euro_plan([1.40, 4.20], {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
        plan_uncapped = tp.compute_whole_euro_plan([1.40, 4.20], {"stake": 25.0, "leg_limit": 0.0, "daily_cap": 0.0})
        self.assertEqual(plan_capped["stakes_eur"], [15, 5])
        self.assertEqual(plan_capped["worst_net_cents"], 100)
        self.assertEqual(plan_uncapped["stakes_eur"], [18, 6])
        self.assertEqual(plan_uncapped["worst_net_cents"], 120)

        # 3. BUG-11 sub-cent ilúzia: 2.0001 / 2.0001 pri 100 € / 60 € -> 50*2.0001 = 100.005,
        # centová podlaha je presne 10000 centov = 0 centov zisku (+0.00 €, NIKDY +0.01 €!).
        bug11 = tp.compute_whole_euro_plan([2.0001, 2.0001], {"stake": 100.0, "leg_limit": 60.0, "daily_cap": 0.0})
        self.assertTrue(bug11["feasible"])
        self.assertFalse(bug11["profitable"])
        self.assertEqual(bug11["worst_net_cents"], 0)
        self.assertEqual(bug11["worst_net_str"], "+0.00")
        self.assertEqual(bug11["roi_pct_str"], "0.00")

        # 4. Skutočný 1-centový zisk po podlahe: 10 * 2.001 = 20.01 -> floor 2001c -> +1c (+0.01 €, 0.05 %),
        # lepšie než 12+12 (rovnaký +1c zisk s menším kapitálom a vyšším ROI!).
        tiny = tp.compute_whole_euro_plan([2.001, 2.001], {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
        self.assertTrue(tiny["profitable"])
        self.assertEqual(tiny["stakes_eur"], [10, 10])
        self.assertEqual(tiny["worst_net_cents"], 1)
        self.assertEqual(tiny["worst_net_str"], "+0.01")
        self.assertEqual(tiny["roi_pct_str"], "0.05")

        # 5. Načítanie z unified owner-stake.json (SUREBET_OWNER_STAKE_FILE).
        with tempfile.TemporaryDirectory() as d:
            stake_file = Path(d) / "owner-stake.json"
            stake_file.write_text(
                json.dumps({
                    "total_stake": 40,
                    "execution": {
                        "leg_limit": 20, "daily_limit": 4, "daily_cap": 0,
                        "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True,
                    },
                }),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(stake_file)}):
                loaded_plan = tp.compute_whole_euro_plan([2.05, 2.05])
                self.assertEqual(loaded_plan["total_cap_eur"], 40)
                self.assertEqual(loaded_plan["leg_cap_eur"], 20)
                self.assertEqual(loaded_plan["stakes_eur"], [20, 20])
                self.assertEqual(loaded_plan["worst_net_cents"], 100)

        # 6. 3-leg celoeurový výpočet vrátane regresného prípadu [3.44, 2.17, 4.50] pri 25 €/15 €.
        plan3 = tp.compute_whole_euro_plan([3.15, 3.40, 3.20], {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
        self.assertTrue(plan3["feasible"] and plan3["profitable"])
        self.assertLessEqual(sum(plan3["stakes_eur"]), 25)
        self.assertLessEqual(max(plan3["stakes_eur"]), 15)
        self.assertGreater(plan3["worst_net_cents"], 0)

        reg3 = tp.compute_whole_euro_plan([3.44, 2.17, 4.50], {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
        self.assertTrue(reg3["feasible"] and reg3["profitable"])
        self.assertEqual(reg3["stakes_eur"], [5, 8, 4])
        self.assertEqual(reg3["total_eur"], 17)
        self.assertEqual(reg3["worst_net_cents"], 20)
        self.assertEqual(reg3["worst_net_str"], "+0.20")

        # 6b. Brute-force parita pre 3-leg (0 odchýlok oproti úplnému prehľadaniu trojíc pri 25 €/15 €).
        from decimal import Decimal
        from fractions import Fraction

        sample_triples = [
            (3.44, 2.17, 4.50),
            (2.05, 3.80, 4.10),
            (1.90, 4.50, 4.20),
            (2.60, 2.95, 3.90),
            (3.01, 3.02, 3.03),
            (1.60, 5.20, 6.40),
            (2.40, 3.30, 3.70),
            (2.25, 3.60, 3.85),
        ]
        for tri in sample_triples:
            got = tp.compute_whole_euro_plan(list(tri), {"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0})
            fps = [Fraction(Decimal(str(x))) for x in tri]
            best_bf = None
            for e0 in range(1, 16):
                for e1 in range(1, min(15, 25 - e0 - 1) + 1):
                    for e2 in range(1, min(15, 25 - e0 - e1) + 1):
                        pays = [(100 * e * fp.numerator) // fp.denominator for e, fp in zip((e0, e1, e2), fps)]
                        tot = 100 * (e0 + e1 + e2)
                        wn = min(pays) - tot
                        roi = Fraction(wn * 100, tot)
                        rk = (0 if wn > 0 else 1, -wn, -roi, e0 + e1 + e2, max(pays) - min(pays), (e0, e1, e2))
                        if best_bf is None or rk < best_bf[0]:
                            best_bf = (rk, [e0, e1, e2], wn)
            self.assertEqual(got["stakes_eur"], best_bf[1], tri)
            self.assertEqual(got["worst_net_cents"], best_bf[2], tri)

    def test_remaining_confirmation_sec_includes_identity_valid_until_on_manual_review(self) -> None:
        row = _r18_row(NOW, manual=True, until_offset=20.0, completed_ago=2.0, cat_ago=2.0, roi=3.0)
        row["identity_valid_until"] = NOW + 2.0
        rem = tp.remaining_confirmation_sec(row, NOW)
        self.assertIsNotNone(rem)
        self.assertAlmostEqual(rem, 2.0, places=6)


@unittest.skipUnless(_HAS_ALERTS, "TelegramAlerter tests require requests (via surebet.notifier)")
class TelegramSmartV2AlerterTests(unittest.TestCase):
    def _mk(self, clock, http=None, **kw):
        return TelegramAlerter(
            TOKEN, CHAT,
            clock=lambda: clock[0],
            opener=http or _FakeHTTP(),
            background=False,
            **kw,
        )

    def test_quiet_hours_dst_suppression_and_toggle(self) -> None:
        # 2026-03-29 05:55 UTC = 07:55 CEST (jarný DST — tiché hodiny!).
        clock = [_utc(2026, 3, 29, 5, 55, 0)]
        http = _FakeHTTP()
        a = self._mk(clock, http)
        row = _r18_row(clock[0])
        self.assertFalse(a.notify(row, row))
        self.assertEqual(http.calls, [])
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("quiet_hours"), 1)

        # 06:00 UTC = 08:00 CEST (aktívne hodiny — prejde).
        clock[0] = _utc(2026, 3, 29, 6, 0, 0)
        row_ok = _r18_row(clock[0])
        self.assertTrue(a.notify(row_ok, row_ok))
        self.assertEqual(len(http.calls), 1)

        # 2026-10-25 21:05 UTC = 22:05 CET (jesenný DST — tiché hodiny!).
        clock[0] = _utc(2026, 10, 25, 21, 5, 0)
        row_fall = _r18_row(clock[0], key="opp-fall")
        self.assertFalse(a.notify(row_fall, row_fall))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("quiet_hours"), 2)

        # Vypnutie quiet_hours cez hot-reload povolí odoslanie aj v noci.
        a.update_config({"quiet_hours_enabled": False})
        self.assertTrue(a.notify(row_fall, row_fall))
        self.assertEqual(len(http.calls), 2)

    def test_two_leg_only_and_high_risk_pair_and_alerts_disabled(self) -> None:
        clock = [NOW]
        http = _FakeHTTP()
        a = self._mk(clock, http)

        # 1. 3-leg zamietnutý ako two_leg_only.
        row3 = _r18_row(
            NOW,
            key="opp-3leg",
            books=("FortunaSK", "NikeSK", "Synottip"),
            prices=(3.15, 3.40, 3.20),
            roi=4.0,
        )
        self.assertFalse(a.notify(row3, row3))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("two_leg_only"), 1)

        # 2. Stake × SYNOTtip zamietnutý ako pair_blocked.
        risky = _r18_row(NOW, key="opp-risky", books=("Stake", "Synottip"), prices=(2.10, 2.10), roi=5.0)
        self.assertFalse(a.notify(risky, risky))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("pair_blocked"), 1)

        # 3. alerts_enabled=False -> alerts_disabled.
        a.update_config({"alerts_enabled": False})
        good = _r18_row(NOW, key="opp-good")
        self.assertFalse(a.notify(good, good))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("alerts_disabled"), 1)
        self.assertEqual(http.calls, [])

        # 4. Povolenie 3-leg + zapnutie alertov doručí 3-leg s 3-nohovým storno poradím.
        a.update_config({"alerts_enabled": True, "two_leg_only": False})
        self.assertTrue(a.notify(row3, row3))
        self.assertEqual(len(http.calls), 1)
        self.assertIn("1. Fortuna (storno 10m) → 2. Niké (storno 5m) → 3. SYNOTtip (tel.)", http.calls[0][1]["text"])

    def test_window_too_short_threshold_notify_and_deliver(self) -> None:
        clock = [NOW]
        http = _FakeHTTP()
        a = self._mk(clock, http)

        # Zostáva 4.9 s (< 5.0 s) -> window_too_short.
        short = _r18_row(NOW, key="opp-short", until_offset=4.9)
        self.assertFalse(a.notify(short, short))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("window_too_short"), 1)
        self.assertEqual(http.calls, [])

        # Aj keď actionable_until je ďaleko, ale confirmed_at ostáva 3 s (27 s z 30 s limitu) -> window_too_short!
        cat_short = _r18_row(NOW, key="opp-cat-short", until_offset=25.0, completed_ago=27.0, cat_ago=27.0, roi=3.0)
        self.assertFalse(a.notify(cat_short, cat_short))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("window_too_short"), 2)

        # Pri refreshi v _deliver čas poskočí a ostane 4.0 s -> zamietne tesne pred HTTP!
        ok_at_notify = _r18_row(NOW, key="opp-race", until_offset=8.0)

        def aging_refresh(_k):
            clock[0] = NOW + 4.0
            return ok_at_notify

        self.assertFalse(a.notify(ok_at_notify, ok_at_notify, refresh=aging_refresh))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("window_too_short"), 3)
        self.assertEqual(http.calls, [])

        # Manuálny riadok s overenou identitou končiacou o 2 s -> window_too_short napriek manual_review_until=+20 s!
        clock[0] = NOW
        man_id_short = _r18_row(NOW, key="opp-man-id", manual=True, until_offset=20.0, completed_ago=2.0, cat_ago=2.0, roi=3.0)
        man_id_short["identity_valid_until"] = NOW + 2.0
        self.assertFalse(a.notify(man_id_short, man_id_short))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("window_too_short"), 4)

        # Zostáva presne 5.0 s -> prejde!
        edge = _r18_row(NOW, key="opp-edge", until_offset=5.0)
        self.assertTrue(a.notify(edge, edge))
        self.assertEqual(len(http.calls), 1)

    def test_daily_limit_once_per_day_notice_and_locked_fail_open(self) -> None:
        clock = [NOW]
        http = _FakeHTTP()
        bt_state = {
            "status": "unlocked",
            "date": "2027-01-15",
            "tickets_placed": 4,
            "daily_limit": 4,
            "daily_limit_reached": True,
            "daily_cap_reached": False,
        }
        a = self._mk(clock, http, daily_limit_provider=lambda: dict(bt_state))

        # 1. Prvý alert po dosiahnutí limitu -> gate daily_limit + presne 1 oznam!
        r1 = _r18_row(NOW, key="opp-d1")
        self.assertFalse(a.notify(r1, r1))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("daily_limit"), 1)
        self.assertEqual(len(http.calls), 1)
        notice_txt = http.calls[0][1]["text"]
        self.assertIn("DENNÝ LIMIT DOSIAHNUTÝ", notice_txt)
        self.assertIn("4 / 4", notice_txt)
        self.assertNotIn(TOKEN, notice_txt)

        # 2. Druhý alert v ten istý deň -> gate daily_limit, ŽIADNY duplicitný oznam!
        r2 = _r18_row(NOW, key="opp-d2", books=("NikeSK", "FortunaSK"))
        self.assertFalse(a.notify(r2, r2))
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("daily_limit"), 2)
        self.assertEqual(len(http.calls), 1)

        # 3. Zvýšenie limitu na 8 otvorí bránu -> alert sa normálne odošle.
        bt_state.update({"daily_limit": 8, "daily_limit_reached": False})
        self.assertTrue(a.notify(r1, r1))
        self.assertEqual(len(http.calls), 2)

        # 4. BetTracker zamknutý -> fail-open (alert prejde, žiaden falošný limit oznam).
        bt_state.update({"status": "locked", "daily_limit_reached": True})
        self.assertTrue(a.notify(r2, r2))
        self.assertEqual(len(http.calls), 3)

        # 5. Počas tichých hodín denný limit NESMIE poslať nočný oznam!
        night_clock = [_utc(2027, 1, 15, 2, 0, 0)]  # 03:00 CET
        night_http = _FakeHTTP()
        night_state = {
            "status": "unlocked",
            "date": "2027-01-15",
            "tickets_placed": 4,
            "daily_limit": 4,
            "daily_limit_reached": True,
            "daily_cap_reached": False,
        }
        b = self._mk(night_clock, night_http, daily_limit_provider=lambda: dict(night_state))
        rn = _r18_row(night_clock[0], key="opp-night")
        self.assertFalse(b.notify(rn, rn))
        self.assertEqual(night_http.calls, [])
        self.assertEqual(b.stats_snapshot()["gate_rejections"].get("quiet_hours"), 1)
        self.assertIsNone(b.stats_snapshot()["gate_rejections"].get("daily_limit"))

    def test_smart_return_group_key_dedup_and_roi_jump_and_return_badge(self) -> None:
        clock = [NOW]
        http = _FakeHTTP()
        a = self._mk(clock, http)
        gk = '["totals_2.5","prematch",[["FortunaSK","prematch","away","fix-1","mkt-1","sel-1"],["Synottip","prematch","home","fix-0","mkt-0","sel-0"]]]'

        # Epizóda 1: Nová (ROI 4.0 %).
        ep1 = _r18_row(
            clock[0], key="opp-ep1", group_key=gk, roi=4.0,
            return_info={"is_returning": False, "occurrence_count": 1, "return_count": 0},
        )
        self.assertTrue(a.notify(ep1, ep1))
        self.assertEqual(len(http.calls), 1)
        self.assertIn("Nová", http.calls[0][1]["text"])

        # Epizóda 2 (iný `key`, ROVNAKÝ `group_key`, ROI 5.2 % < +3 pb) -> potlačená bez spamu!
        clock[0] = NOW + 300.0
        ep2 = _r18_row(
            clock[0], key="opp-ep2-different-key", group_key=gk, roi=5.2,
            return_info={"is_returning": True, "occurrence_count": 2, "return_count": 1, "peak_roi_pct": 5.2},
        )
        self.assertFalse(a.notify(ep2, ep2))
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(a.stats_snapshot()["gate_rejections"].get("roi_jump_below_threshold"), 1)

        # Epizóda 3 (ROVNAKÝ `group_key`, ROI 7.5 % >= +3 pb, čerstvé potvrdenie) -> prejde ako ROI jump + Návrat č. 2!
        clock[0] = NOW + 600.0
        ep3 = _r18_row(
            clock[0], key="opp-ep3-different-key", group_key=gk, roi=7.5,
            return_info={"is_returning": True, "occurrence_count": 3, "return_count": 2, "peak_roi_pct": 7.5},
        )
        self.assertTrue(a.notify(ep3, ep3))
        self.assertEqual(len(http.calls), 2)
        t3 = http.calls[1][1]["text"]
        self.assertEqual(t3.splitlines()[0], "📈 ZVÝŠENIE ROI: +4.00 % → +7.50 %")
        self.assertIn("Návrat č. 2", t3)

        # Epizóda 4 po uplynutí 3600 s cooldownu -> doručí sa normálne s Návrat č. 3.
        clock[0] = NOW + 4300.0
        ep4 = _r18_row(
            clock[0], key="opp-ep4", group_key=gk, roi=4.0,
            return_info={"is_returning": True, "occurrence_count": 4, "return_count": 3, "peak_roi_pct": 7.5},
        )
        self.assertTrue(a.notify(ep4, ep4))
        self.assertEqual(len(http.calls), 3)
        self.assertIn("Návrat č. 3", http.calls[2][1]["text"])

    def test_actionable_r18_format_storno_whole_euro_settlement_ttl(self) -> None:
        row = _r18_row(
            NOW,
            books=("Synottip", "FortunaSK"),  # naschvál obrátené poradie na vstupe
            prices=(2.05, 2.05),
            roi=2.50,
            until_offset=14.9,
            settlement_tiers={"completed": "verified", "postponement": "different"},
            return_info={"is_returning": True, "occurrence_count": 3, "return_count": 2, "peak_roi_pct": 3.40},
            manual=True,
        )
        text = format_alert(
            row,
            now=NOW,
            exec_policy={"stake": 25.0, "leg_limit": 15.0, "daily_cap": 0.0},
        )
        # 1. Storno poradie: Fortuna prvá (10m), SYNOTtip druhý (tel.).
        self.assertIn("1. Fortuna (storno 10m) → 2. SYNOTtip (tel.)", text)
        self.assertLess(text.index("1. <b>FortunaSK</b>"), text.index("2. <b>Synottip</b>"))
        # 2. Celoeurové vklady (25 € / 15 €): 12 € + 12 € = 24 €, zisk +0.60 € (+2.50 %).
        self.assertIn("limit 25 € / noha 15 €", text)
        self.assertIn("12 € + 12 € = <code>24</code> €", text)
        self.assertIn("<b>+0.60 €</b> (+2.50 %)", text)
        # 3. Dvojúrovňový settlement odznak s detailom odkladu.
        self.assertIn("Pravidlá dohraného zápasu zhodné", text)
        self.assertIn("Rozdiel pri odložení alebo prerušení zápasu (Fortuna: D+1 vs SYNOTtip: nejednoznačné)", text)
        # 4. Zostávajúca platnosť konzervatívne zaokrúhlená nadol (14.9 -> 14 s).
        self.assertIn("zostáva 14 s", text)
        # 5. Počet návratov.
        self.assertIn("Návrat č. 2", text)

        # BUG-11 test priamo vo formáte: 2.0001 / 2.0001 nesmie nikdy zobraziť +0.01 €!
        bug11_row = _r18_row(NOW, books=("FortunaSK", "Tipos"), prices=(2.0001, 2.0001), roi=0.01)
        bug11_text = format_alert(
            bug11_row,
            now=NOW,
            exec_policy={"stake": 100.0, "leg_limit": 60.0, "daily_cap": 0.0},
        )
        self.assertIn("bez garantovaného zisku", bug11_text)
        self.assertIn("+0.00 €", bug11_text)
        self.assertNotIn("+0.01 €", bug11_text)

        # Súlad `Platné do:` času so `(zostáva X s)`, keď `completed_at + limit < actionable_until`.
        tight_row = _r18_row(NOW, until_offset=25.0, completed_ago=20.0, cat_ago=18.0, roi=3.0)
        tight_text = format_alert(tight_row, now=NOW)
        self.assertIn("09:00:10 CET (zostáva 10 s)", tight_text)
        self.assertNotIn("09:00:25 CET", tight_text)

    def test_send_message_and_passive_last_digest_at_and_no_secret_leaks(self) -> None:
        clock = [NOW]
        http = _FakeHTTP()
        digest_ts = NOW - 120.0
        a = self._mk(clock, http, digest_status_fn=lambda: {"last_digest_at": digest_ts})

        kind, ok = a.send_message("<b>Ranný súhrn</b>")
        self.assertEqual((kind, ok), ("successes", True))
        self.assertEqual(len(http.calls), 1)
        # send_message nezvyšuje real-time alert countery.
        snap = a.stats_snapshot()
        self.assertEqual(snap["attempted"], 0)
        self.assertEqual(snap["successes"], 0)
        self.assertEqual(snap["last_digest_at"], digest_ts)
        self.assertEqual(
            set(snap.keys()),
            {"attempted", "successes", "http_errors", "errors", "cooldown", "gate_rejections", "last_digest_at"},
        )
        blob = json.dumps({"stats": snap, "config": a.config_snapshot()})
        self.assertNotIn(TOKEN, blob)
        self.assertNotIn(CHAT, blob)

        # Disabled alerter: žiadna sieť.
        disabled_http = _FakeHTTP()
        dis = TelegramAlerter("", "", opener=disabled_http, background=False)
        self.assertEqual(dis.send_message("x"), ("disabled", False))
        self.assertEqual(disabled_http.calls, [])

        # Chybný digest_status_fn nikdy nezhodí pasívny stats_snapshot().
        broken = self._mk(clock, http, digest_status_fn=lambda: 1 / 0)
        self.assertIsNone(broken.stats_snapshot()["last_digest_at"])

        # Zlyhanie transportu neloguje token ani chat_id.
        records: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, rec):
                records.append(rec.getMessage())

        fail_a = self._mk(clock, _FakeHTTP(fail=True))
        logger = logging.getLogger(tg.__name__)
        handler = _Capture()
        logger.addHandler(handler)
        try:
            self.assertEqual(fail_a.send_message("digest"), ("errors", False))
        finally:
            logger.removeHandler(handler)
        self.assertTrue(all(TOKEN not in m and CHAT not in m for m in records), records)


if __name__ == "__main__":
    unittest.main()
