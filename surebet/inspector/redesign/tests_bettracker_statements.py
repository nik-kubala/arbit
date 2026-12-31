"""Comprehensive offline unit, security, and ledger-conservation tests for bettracker_statements.

Pure Python stdlib + SQLite only. Zero network calls, zero production paths touched.
Run via:
  python3 -m unittest surebet.inspector.redesign.tests_bettracker_statements
or:
  python3 -m surebet.inspector.redesign.tests_bettracker_statements
"""
from __future__ import annotations

import base64
import io
import json
import sqlite3
import tempfile
import unittest
import uuid
import zipfile
from datetime import datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from . import bettracker_accounts as A
from . import bettracker_journal as J
from . import bettracker_statements as S
from .bettracker_schema import migrate
from .bettracker_store import BetError, Ledger, _json
from .tests_bettracker_accounts import rules as _default_rules

TZ = ZoneInfo("Europe/Bratislava")
US = 1_000_000


def _us(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> int:
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=TZ).timestamp() * US)


def _tmp_dir():
    """Avoid macOS /var -> /private/var symlink rejection in check_writer_path."""
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(dir=base)


def _req(action: str, data: dict, control: int = 0, **versions) -> dict:
    return {
        "request_id": str(uuid.uuid4()),
        "action": action,
        "data": data,
        "confirmed": True,
        "expected": {"control": control, **versions},
    }


def _db_fingerprint(db: sqlite3.Connection) -> tuple:
    tables = (
        "accounts",
        "operations",
        "tickets",
        "holds",
        "attempts",
        "events",
        "entries",
        "payments",
        "reviews",
        "commands",
    )
    return tuple(
        tuple(tuple(r) for r in db.execute(f"SELECT * FROM {t}").fetchall())
        for t in tables
    )


def _assert_v2_conservation(db: sqlite3.Connection, acc_ids: list[str], label: str) -> None:
    """Exact Fraction capital & stake conservation + bettracker_journal.verify."""
    J.verify(db)
    for acc in acc_ids:
        raw = dict(
            db.execute(
                "SELECT COALESCE(SUM(cash),0) cash, COALESCE(SUM(held),0) held,"
                " COALESCE(SUM(open_cost),0) open_cost, COALESCE(SUM(turnover),0) turnover,"
                " COALESCE(SUM(settled_cost),0) settled_cost, COALESCE(SUM(pnl),0) pnl"
                " FROM entries WHERE account=?",
                (acc,),
            ).fetchone()
        )
        eff = A._sums(db, acc)
        for col in ("cash", "held", "open_cost", "turnover", "settled_cost", "pnl"):
            assert raw[col] == eff[col], f"[{label}] raw!=eff {col}: {raw[col]} != {eff[col]}"

        cash_flows = db.execute(
            "SELECT COALESCE(SUM(x.cash),0) FROM entries x JOIN events e ON e.seq=x.seq"
            " WHERE x.account=? AND x.kind IN ('cash','adjust','legacy_opening')"
            " AND e.reverses IS NULL AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=e.seq)",
            (acc,),
        ).fetchone()[0]
        reopen_debits = db.execute(
            "SELECT COALESCE(SUM(-x.cash),0) FROM entries x JOIN events e ON e.seq=x.seq"
            " WHERE x.account=? AND x.kind='reopen_debit'"
            " AND e.reverses IS NULL AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=e.seq)",
            (acc,),
        ).fetchone()[0]

        available = raw["cash"] - raw["held"]
        lhs = Fraction(available + raw["held"] + raw["open_cost"], 100)
        rhs = Fraction(cash_flows + raw["pnl"] - reopen_debits, 100)
        assert lhs == rhs, f"[{label}] CAPITAL CONSERVATION BROKEN: {lhs} != {rhs}"
        assert raw["open_cost"] + raw["settled_cost"] == raw["turnover"], (
            f"[{label}] STAKE CONSERVATION BROKEN: {raw}"
        )


def _build_xlsx(
    sheets: list[tuple[str, str | bytes]],
    *,
    shared_strings: list[str] | None = None,
    styles_xml: str | None = None,
    date1904: bool = False,
    extra_entries: dict[str, bytes] | None = None,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """Create a genuine minimal OOXML .xlsx archive in memory using stdlib zipfile."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        wb_sheets = []
        rel_items = []
        for idx, (name, ws_xml) in enumerate(sheets, start=1):
            rid = f"rId{idx}"
            wb_sheets.append(f'<sheet name="{name}" sheetId="{idx}" r:id="{rid}"/>')
            rel_items.append(
                f'<Relationship Id="{rid}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)
        pr = '<workbookPr date1904="1"/>' if date1904 else ""
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"{pr}<sheets>{''.join(wb_sheets)}</sheets></workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(rel_items)}</Relationships>",
        )
        if shared_strings is not None:
            sis = "".join(f"<si>{s}</si>" if s.startswith("<") else f"<si><t>{s}</t></si>" for s in shared_strings)
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"{sis}</sst>",
            )
        if styles_xml is not None:
            zf.writestr("xl/styles.xml", styles_xml)
        if extra_entries:
            for k, v in extra_entries.items():
                zf.writestr(k, v)
    return buf.getvalue()


def _seed_v2_ledger(tmpdir: Path, now_us: int) -> tuple[Ledger, str, dict[str, str]]:
    """Create a real BetTracker v2 Ledger with Fortuna account, cashflows, and varied tickets."""
    db_path = tmpdir / "bt_v2.sqlite"
    migrate(None, db_path, now=now_us - 30 * 86400 * US)
    ledger = Ledger(db_path, now=lambda: now_us)

    def _acc_ver(aid: str) -> int:
        return next(a["version"] for a in ledger.read("overview")["accounts"] if a["id"] == aid)

    # Create Fortuna account
    acc = ledger.apply(
        "owner",
        _req("account", {"book": "fortuna", "alias": "hlavny", "currency": "EUR", "scale": 2}),
    )["detail"]["account"]

    t_open = _us(2026, 12, 10, 9, 0, 0)
    ev_open = {"type": "account_statement", "reference": "OPEN-001", "at_us": t_open}
    ledger.apply(
        "owner",
        _req("policy", {"account": acc, "rules": _default_rules()}, accounts={acc: _acc_ver(acc)}),
    )
    ledger.apply(
        "owner",
        _req(
            "cash",
            {"account": acc, "kind": "opening", "amount_minor": 100000, "effective_us": t_open, "evidence": ev_open},
            accounts={acc: _acc_ver(acc)},
        ),
    )
    # Deposit +250.00 EUR
    t_dep = _us(2026, 12, 11, 10, 15, 0)
    ledger.apply(
        "owner",
        _req(
            "cash",
            {
                "account": acc,
                "kind": "deposit",
                "amount_minor": 25000,
                "effective_us": t_dep,
                "evidence": {"type": "account_statement", "reference": "DEP-2026-01", "at_us": t_dep},
            },
            accounts={acc: _acc_ver(acc)},
        ),
    )
    # Withdrawal -100.00 EUR
    t_wd = _us(2026, 12, 12, 11, 30, 0)
    ledger.apply(
        "owner",
        _req(
            "cash",
            {
                "account": acc,
                "kind": "withdrawal",
                "amount_minor": 10000,
                "effective_us": t_wd,
                "evidence": {"type": "account_statement", "reference": "WD-2026-01", "at_us": t_wd},
            },
            accounts={acc: _acc_ver(acc)},
        ),
    )

    def _add_external_ticket(
        *,
        ext_id: str | None,
        stake: int,
        odds: str,
        at_us: int,
        submission: str = "accepted",
        home: str = "Slovan",
        away: str = "Zilina",
        outcome: str = "home",
        ref_suffix: str,
    ) -> tuple[str, str]:
        snap = {
            "sport": "soccer",
            "home": home,
            "away": away,
            "canonical_market": "h2h",
            "start": float(at_us // US + 7200),
            "competition": "Nike liga",
        }
        native = {
            "bookmaker": "FortunaSK",
            "outcome": outcome,
            "description": f"{home} - {away}",
            "source": "fortuna",
            "fixture": f"fx-{ref_suffix}",
            "market_id": f"m-{ref_suffix}",
            "selection_id": f"s-{ref_suffix}",
            "trace": f"fortuna|m-{ref_suffix}|s-{ref_suffix}",
        }
        ev = {"type": "operator_receipt", "reference": f"rcpt-{ref_suffix}", "at_us": at_us}
        if submission == "accepted":
            details = {
                "external_id": ext_id,
                "accepted_minor": stake,
                "accepted_odds": odds,
                "accepted_us": at_us,
                "evidence": ev,
            }
        elif submission == "unknown":
            details = {
                "reason": "timeout",
                "effective_us": at_us,
                "upper_minor": stake,
                "attempted_minor": stake,
                "evidence": ev,
            }
        else:
            details = {
                "reason": "odds_changed",
                "effective_us": at_us,
                "attempted_minor": stake,
                "evidence": ev,
            }
        res = ledger.apply(
            "owner",
            _req(
                "record_external",
                {
                    "account": acc,
                    "snapshot": snap,
                    "native": native,
                    "submission": submission,
                    "details": details,
                },
                accounts={acc: _acc_ver(acc)},
            ),
        )
        return res["detail"]["op"], res["detail"]["ticket"]

    def _settle_ticket(op_id: str, tid: str, *, result: str, cost: int, gross: int, fee: int, at_us: int, ref: str):
        op_v = ledger.read("operations", {"id": op_id})["items"][0]["version"]
        t_v = next(t["version"] for t in ledger.read("operations", {"id": op_id})["items"][0]["tickets"] if t["id"] == tid)
        dec_res = ledger.apply(
            "owner",
            _req(
                "decision",
                {
                    "op": op_id,
                    "ticket": tid,
                    "result": result,
                    "decided_us": at_us,
                    "cost_minor": cost,
                    "evidence": {"type": "account_history", "reference": f"dec-{ref}", "at_us": at_us},
                },
                op=op_v,
                ticket=t_v,
                accounts={acc: _acc_ver(acc)},
            ),
        )
        dec_seq = dec_res["detail"]["seq"]
        if result != "lost":
            op_v = ledger.read("operations", {"id": op_id})["items"][0]["version"]
            t_v = next(t["version"] for t in ledger.read("operations", {"id": op_id})["items"][0]["tickets"] if t["id"] == tid)
            ledger.apply(
                "owner",
                _req(
                    "credit",
                    {
                        "op": op_id,
                        "ticket": tid,
                        "decision_seq": dec_seq,
                        "cost_minor": cost,
                        "gross_minor": gross,
                        "fee_minor": fee,
                        "credited_us": at_us + 60 * US,
                        "evidence": {"type": "account_statement", "reference": f"crd-{ref}", "at_us": at_us + 60 * US},
                    },
                    op=op_v,
                    ticket=t_v,
                    accounts={acc: _acc_ver(acc)},
                ),
            )

    tids: dict[str, str] = {}
    # 1. Exact won ticket (FT-1001): stake 50.00, odds 2.05, payout 102.50 (no fee)
    op1, t1 = _add_external_ticket(
        ext_id="FT-1001", stake=5000, odds="2.05", at_us=_us(2026, 12, 13, 14, 0, 0), ref_suffix="1"
    )
    _settle_ticket(op1, t1, result="won", cost=5000, gross=10250, fee=0, at_us=_us(2026, 12, 13, 18, 0, 0), ref="1")
    tids["won_exact"] = t1

    # 2. Settled lost ticket (FT-1002): stake 30.00, odds 1.95, payout 0
    op2, t2 = _add_external_ticket(
        ext_id="FT-1002", stake=3000, odds="1.95", at_us=_us(2026, 12, 13, 15, 0, 0), ref_suffix="2"
    )
    _settle_ticket(op2, t2, result="lost", cost=3000, gross=0, fee=0, at_us=_us(2026, 12, 13, 19, 0, 0), ref="2")
    tids["lost_exact"] = t2

    # 3. Open accepted ticket (FT-1003): stake 40.00, odds 2.1, open
    _, t3 = _add_external_ticket(
        ext_id="FT-1003", stake=4000, odds="2.1", at_us=_us(2026, 12, 14, 10, 0, 0), ref_suffix="3"
    )
    tids["open_exact"] = t3

    # 4. Missing-from-statement accepted ticket inside date range (FT-MISSING-1)
    _, t4 = _add_external_ticket(
        ext_id="FT-MISSING-1", stake=2500, odds="1.85", at_us=_us(2026, 12, 14, 11, 0, 0), ref_suffix="4"
    )
    tids["missing_in_range"] = t4

    # 5. Unknown-submission ticket without external_id (stake 50.00, odds 2.2, at 2026-12-14 12:00)
    _, t5 = _add_external_ticket(
        ext_id=None,
        stake=5000,
        odds="2.2",
        at_us=_us(2026, 12, 14, 12, 0, 0),
        submission="unknown",
        ref_suffix="5",
    )
    # Give t5 planned_odds so heuristic matcher can see its declared odds cleanly
    with ledger.locked(write=True) as db:
        db.execute("UPDATE tickets SET planned_minor=?, planned_odds=? WHERE id=?", (5000, "2.2", t5))
    tids["unknown_no_ext"] = t5

    # 6. Two identical-stake/time/odds unknown tickets for ambiguity testing (no external_id)
    _, t6a = _add_external_ticket(
        ext_id=None,
        stake=2000,
        odds="1.9",
        at_us=_us(2026, 12, 14, 13, 0, 0),
        submission="unknown",
        ref_suffix="6a",
    )
    _, t6b = _add_external_ticket(
        ext_id=None,
        stake=2000,
        odds="1.9",
        at_us=_us(2026, 12, 14, 13, 10, 0),
        submission="unknown",
        ref_suffix="6b",
    )
    with ledger.locked(write=True) as db:
        db.execute("UPDATE tickets SET planned_minor=?, planned_odds=? WHERE id=?", (2000, "1.9", t6a))
        db.execute("UPDATE tickets SET planned_minor=?, planned_odds=? WHERE id=?", (2000, "1.9", t6b))
    tids["ambig_a"] = t6a
    tids["ambig_b"] = t6b

    # 7. Outside-range ticket (2026-12-01) that must NOT appear in unmatched_ledger for Dec 13-14 statement
    _, t7 = _add_external_ticket(
        ext_id="FT-OLD-001", stake=1500, odds="2.5", at_us=_us(2026, 12, 1, 12, 0, 0), ref_suffix="7"
    )
    tids["outside_range"] = t7

    with ledger.locked() as db:
        _assert_v2_conservation(db, [acc], "seed_v2_ledger")
    return ledger, acc, tids


class TestCsvStatementParser(unittest.TestCase):
    def test_exact_scale_before_decimal_context_can_round(self):
        long = "1." + "0" * 29 + "1"
        data = f"ticket_id;date;stake;odds;status\nAA;2026-03-29;{long};2.00;open\n"
        row, = S.parse_statement_bytes(data.encode(), "stake.csv", bookmaker="fortuna")["rows"]
        self.assertIn("stake:sub_minor_precision", row["errors"])
        with localcontext() as ctx:
            ctx.prec = 2
            for value, expected in (("-1.230000", (-123, None)), ("1.231", (None, "sub_minor_precision")),
                                    ("1.23E+2", (12300, None)), ("0E-999999", (0, None)),
                                    ("1E+30", (None, "amount_overflow"))):
                self.assertEqual(S._decimal_to_minor(Decimal(value), scale=2, allow_negative=True), expected)

    def test_slovak_semicolon_bom_comma_decimals_and_preamble(self):
        csv_text = (
            "Výpis účtu FortunaSK\r\n"
            "Obdobie: 13.12.2026 - 14.12.2026\r\n"
            "\r\n"
            "Číslo tiketu;Dátum;Čas;Zápas;Vklad;Kurz;Výhra;Stav;Zostatok;Mena\r\n"
            "FT-1001;13.12.2026;14:00;ŠK Slovan – Žilina;50,00 €;2,05;102,50 €;Výherný;1 234,56 €;EUR\r\n"
            "FT-1002;13.12.2026;15:00:30;Sparta – Slavia;30,00;1,95;0,00;Preherný;1 204,56;EUR\r\n"
            "FT-1003;14.12.2026;10:00;Real – Barca;40,00;2,10;-;Otvorený;1 164,56;EUR\r\n"
            "FT-1004;14.12.2026;10:30;Alcaraz – Sinner;25,00;1,00;25,00;Vrátený;1 164,56;EUR\r\n"
            "Spolu;;;;145,00;;127,50;;;\r\n"
        )
        raw = b"\xef\xbb\xbf" + csv_text.encode("utf-8")
        res = S.parse_statement_bytes(raw, "fortuna_vypis.csv", bookmaker="FortunaSK")

        self.assertEqual(res["format"], "csv")
        self.assertEqual(res["encoding"], "utf-8-sig")
        self.assertEqual(res["delimiter"], ";")
        self.assertEqual(res["bookmaker"], "fortuna")
        self.assertEqual(res["header_row_number"], 4)
        self.assertEqual(len(res["rows"]), 5)

        r0 = res["rows"][0]
        self.assertTrue(r0["parse_ok"])
        self.assertEqual(r0["row_number"], 5)
        self.assertEqual(r0["row_kind"], "bet")
        self.assertEqual(r0["external_ticket_id"], "FT-1001")
        self.assertEqual(r0["stake_minor"], 5000)
        self.assertEqual(r0["payout_minor"], 10250)
        self.assertEqual(r0["balance_minor"], 123456)
        self.assertEqual(r0["odds"], "2.05")
        self.assertEqual(r0["status"], "won")
        self.assertEqual(r0["timestamp_us"], _us(2026, 12, 13, 14, 0, 0))
        self.assertEqual(r0["timestamp_precision"], "datetime")

        # Open bet with '-' payout is valid (None payout)
        r2 = res["rows"][2]
        self.assertTrue(r2["parse_ok"])
        self.assertEqual(r2["status"], "open")
        self.assertIsNone(r2["payout_minor"])
        self.assertEqual(r2["odds"], "2.1")

        # Voided bet with unit odds 1,00 preserved cleanly with warning
        r3 = res["rows"][3]
        self.assertTrue(r3["parse_ok"])
        self.assertEqual(r3["status"], "void")
        self.assertEqual(r3["odds"], "1")
        self.assertIn("unit_odds", r3["warnings"])

        # Footer row preserved with warning (never silently dropped)
        r4 = res["rows"][4]
        self.assertEqual(r4["row_kind"], "unknown")
        self.assertIn("summary_or_footer_row", r4["warnings"])

    def test_cp1250_slovak_encoding(self):
        csv_text = (
            "Číslo tiketu;Dátum;Stávková;Vklad;Kurz;Výhra;Stav;Zápas\n"
            "NK-99;14.12.2026 12:30;Niké;1 050,25 €;1,85;1 942,96 €;Výherný;Košice – Trenčín\n"
        )
        raw = csv_text.encode("cp1250")
        res = S.parse_statement_bytes(raw, "nike_cp1250.csv")
        self.assertEqual(res["encoding"], "cp1250")
        self.assertEqual(res["delimiter"], ";")
        self.assertEqual(len(res["rows"]), 1)
        row = res["rows"][0]
        self.assertTrue(row["parse_ok"])
        self.assertEqual(row["bookmaker"], "nike")
        self.assertEqual(row["stake_minor"], 105025)
        self.assertEqual(row["payout_minor"], 194296)
        self.assertEqual(row["status"], "won")
        self.assertEqual(row["event"], "Košice – Trenčín")

    def test_latin1_fallback_and_english_comma_tsv(self):
        # Byte 0x81 is invalid in cp1250, forces latin-1 fallback cleanly
        raw_l1 = b"ticket_id,date,stake,odds,payout,status,event\nT-1,2026-12-14 10:00,50.00,2.00,100.00,won,Caf\xe9 \x81\n"
        res_l1 = S.parse_statement_bytes(raw_l1, "latin1.csv", bookmaker="stake")
        self.assertEqual(res_l1["encoding"], "latin-1")
        self.assertEqual(res_l1["delimiter"], ",")
        self.assertEqual(res_l1["rows"][0]["stake_minor"], 5000)
        self.assertEqual(res_l1["rows"][0]["payout_minor"], 10000)
        self.assertEqual(res_l1["rows"][0]["odds"], "2")

        # US comma CSV with quoted thousands, lowercase iso t/z, accounting parens, and cashflows
        us_csv = (
            'ticket_id,timestamp,type,stake,odds,payout,amount,status,balance\n'
            'ST-1,2026-12-14t09:00:00z,bet,"1,234.56",2.10,"2,592.58",,won,"5,000.00"\n'
            'DEP-1,2026-12-14 08:00:00,deposit,,,,"500.00",,"2,907.42"\n'
            'WD-1,2026-12-14 12:00:00,withdrawal,,,,(200.00),,"4,800.00"\n'
        ).encode("utf-8")
        res_us = S.parse_statement_bytes(us_csv, "stake_en.csv", bookmaker="stake")
        self.assertEqual(res_us["delimiter"], ",")
        self.assertEqual(res_us["rows"][0]["stake_minor"], 123456)
        self.assertEqual(res_us["rows"][0]["payout_minor"], 259258)
        self.assertEqual(res_us["rows"][0]["balance_minor"], 500000)
        self.assertEqual(res_us["rows"][1]["row_kind"], "deposit")
        self.assertEqual(res_us["rows"][1]["amount_minor"], 50000)
        self.assertEqual(res_us["rows"][2]["row_kind"], "withdrawal")
        self.assertEqual(res_us["rows"][2]["amount_minor"], -20000)

        # Tab-delimited
        tsv = b"ticket_id\tdate\tstake\todds\tstatus\nTB-1\t2026-12-14\t10.00\t1.90\topen\n"
        res_tsv = S.parse_statement_bytes(tsv, "tab.csv", bookmaker="tipos")
        self.assertEqual(res_tsv["delimiter"], "\t")
        self.assertEqual(res_tsv["rows"][0]["timestamp_precision"], "date")
        self.assertEqual(res_tsv["rows"][0]["stake_minor"], 1000)

    def test_malformed_rows_preserved_never_discarded(self):
        csv_text = (
            "ticket_id;datum;vklad;kurz;vyhra;stav\n"
            "BAD-1;14.12.2026 12:00;abc;2,00;100,00;won\n"
            "BAD-2;14.12.2026 12:00;10,125;2,00;20,25;won\n"
            "BAD-3;99.99.2026 12:00;10,00;0,50;0,00;lost\n"
            "DST-GAP;2026-03-29 02:30:00;10,00;2,00;20,00;won\n"
            "DST-FOLD;2026-10-25 02:30:00;10,00;2,00;20,00;won\n"
            "OK-1;14.12.2026 13:00;10,00;2,00;20,00;won\n"
        ).encode("utf-8")
        res = S.parse_statement_bytes(csv_text, "malformed.csv", bookmaker="fortuna")
        self.assertEqual(len(res["rows"]), 6)
        self.assertEqual(res["stats"]["error_rows"], 4)
        self.assertEqual(res["stats"]["valid_rows"], 2)

        # BAD-1: bad stake preserved with raw value
        self.assertFalse(res["rows"][0]["parse_ok"])
        self.assertIn("stake:invalid_number", res["rows"][0]["errors"])
        self.assertEqual(res["rows"][0]["raw"]["vklad"], "abc")

        # BAD-2: sub-cent precision rejected (no silent rounding!)
        self.assertFalse(res["rows"][1]["parse_ok"])
        self.assertIn("stake:sub_minor_precision", res["rows"][1]["errors"])

        # BAD-3: invalid date + odds < 1
        self.assertFalse(res["rows"][2]["parse_ok"])
        self.assertIn("timestamp:invalid_timestamp", res["rows"][2]["errors"])
        self.assertIn("odds:must_be_gt_1", res["rows"][2]["errors"])

        # DST-GAP: nonexistent spring-forward wall time -> error
        self.assertFalse(res["rows"][3]["parse_ok"])
        self.assertIn("timestamp:nonexistent_dst_time", res["rows"][3]["errors"])

        # DST-FOLD: ambiguous fall-back wall time -> parsed with warning
        self.assertTrue(res["rows"][4]["parse_ok"])
        self.assertIn("ambiguous_dst_time", res["rows"][4]["warnings"])

    def test_limits_and_base64_validation(self):
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(b"", "empty.csv")
        self.assertEqual(ctx.exception.code, "invalid_statement")

        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(b"a,b\n1,2\n", "big.csv", max_bytes=4)
        self.assertEqual(ctx.exception.code, "statement_too_large")
        self.assertEqual(ctx.exception.status, 413)

        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(b"ticket_id,stake\n" + b"T,10\n" * 10, "many.csv", max_rows=5)
        self.assertEqual(ctx.exception.code, "statement_too_many_rows")

        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(b"hello", "statement.pdf")
        self.assertEqual(ctx.exception.code, "unsupported_format")

        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(b"a,b\x00c\n", "nulls.csv")
        self.assertEqual(ctx.exception.code, "invalid_csv")

        b64 = base64.b64encode(b"ticket_id,stake\nT1,10\n").decode("ascii")
        self.assertEqual(S.decode_statement_base64(b64), b"ticket_id,stake\nT1,10\n")
        with self.assertRaises(S.StatementParseError) as ctx:
            S.decode_statement_base64("!!!not-base64!!!")
        self.assertEqual(ctx.exception.code, "invalid_statement")
        with self.assertRaises(S.StatementParseError) as ctx:
            S.decode_statement_base64(b64, max_bytes=5)
        self.assertEqual(ctx.exception.code, "statement_too_large")


class TestXlsxStatementParserAndSecurity(unittest.TestCase):
    def test_xlsx_shared_strings_inline_dates_sparse_cols_and_multisheet(self):
        # Excel serial for 2026-12-13 14:00:00 (1900 date system):
        # days from 1899-12-30 to 2026-12-13 = 46369; 14:00 = 14/24 = 0.5833333333333334
        serial_dt = "46369.583333333333"
        serial_date = "46370"  # 2026-12-14

        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="1">'
            '<numFmt numFmtId="164" formatCode="dd.mm.yyyy hh:mm"/>'
            "</numFmts>"
            '<cellXfs count="3">'
            '<xf numFmtId="0"/>'
            '<xf numFmtId="14"/>'
            '<xf numFmtId="164"/>'
            "</cellXfs>"
            "</styleSheet>"
        )
        shared = [
            "Číslo tiketu",
            "Dátum",
            "Vklad",
            "Kurz",
            "Výhra",
            "Stav",
            "Zostatok",
            "<r><t>FT-</t><t>1001</t></r>",  # rich text shared string
            "Výherný",
        ]
        # Note sparse columns: skip B, use C/D/E/F/G, and also test column AA (col 26)
        sheet1_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="C1" t="s"><v>1</v></c>'
            '<c r="D1" t="s"><v>2</v></c>'
            '<c r="E1" t="s"><v>3</v></c>'
            '<c r="F1" t="s"><v>4</v></c>'
            '<c r="G1" t="s"><v>5</v></c>'
            '<c r="AA1" t="inlineStr"><is><t>Zostatok</t></is></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" t="s"><v>7</v></c>'
            f'<c r="C2" s="2"><v>{serial_dt}</v></c>'
            '<c r="D2"><v>50</v></c>'
            '<c r="E2"><v>2.05</v></c>'
            '<c r="F2"><f>D2*E2</f><v>102.5</v></c>'
            '<c r="G2" t="s"><v>8</v></c>'
            '<c r="AA2"><v>1234.56</v></c>'
            "</row>"
            '<row r="4">'
            '<c r="A4" t="inlineStr"><is><r><t>FT-</t></r><r><t>1003</t></r></is></c>'
            f'<c r="C4" s="1"><v>{serial_date}</v></c>'
            '<c r="D4"><v>40</v></c>'
            '<c r="E4"><v>2.10</v></c>'
            '<c r="G4" t="str"><v>Otvorený</v></c>'
            '<c r="AA4" t="e"><v>#VALUE!</v></c>'
            "</row>"
            "</sheetData></worksheet>"
        )
        sheet2_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>ticket_id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>stake</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>status</t></is></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" t="inlineStr"><is><t>S2-TICKET</t></is></c>'
            '<c r="B2"><v>75.5</v></c>'
            '<c r="C2" t="inlineStr"><is><t>won</t></is></c>'
            "</row>"
            "</sheetData></worksheet>"
        )
        xlsx_bytes = _build_xlsx(
            [("Fortuna", sheet1_xml), ("BonusSheet", sheet2_xml)],
            shared_strings=shared,
            styles_xml=styles_xml,
        )

        # Default sheet 0
        res = S.parse_statement_bytes(xlsx_bytes, "statement.xlsx", bookmaker="fortuna")
        self.assertEqual(res["format"], "xlsx")
        self.assertEqual(res["sheet_name"], "Fortuna")
        self.assertEqual(res["sheets"], ["Fortuna", "BonusSheet"])
        self.assertEqual(len(res["rows"]), 2)

        r0 = res["rows"][0]
        self.assertTrue(r0["parse_ok"])
        self.assertEqual(r0["row_number"], 2)
        self.assertEqual(r0["external_ticket_id"], "FT-1001")
        self.assertEqual(r0["stake_minor"], 5000)
        self.assertEqual(r0["odds"], "2.05")
        self.assertEqual(r0["payout_minor"], 10250)
        self.assertEqual(r0["status"], "won")
        self.assertEqual(r0["balance_minor"], 123456)
        self.assertEqual(r0["timestamp_us"], _us(2026, 12, 13, 14, 0, 0))
        self.assertEqual(r0["timestamp_precision"], "datetime")

        # Row 4: sparse empty F4, inlineStr rich text, date-only serial, Excel #VALUE! error in balance preserved
        r1 = res["rows"][1]
        self.assertEqual(r1["row_number"], 4)
        self.assertEqual(r1["external_ticket_id"], "FT-1003")
        self.assertEqual(r1["timestamp_precision"], "date")
        self.assertEqual(r1["timestamp_us"], _us(2026, 12, 14, 0, 0, 0))
        self.assertEqual(r1["stake_minor"], 4000)
        self.assertIsNone(r1["payout_minor"])
        self.assertEqual(r1["status"], "open")
        self.assertFalse(r1["parse_ok"])
        self.assertIn("balance:invalid_number", r1["errors"])
        self.assertEqual(r1["raw"]["Zostatok"], "#VALUE!")

        # Select second sheet by name & index
        res_s2 = S.parse_statement_bytes(xlsx_bytes, "statement.xlsx", sheet="BonusSheet")
        self.assertEqual(res_s2["sheet_name"], "BonusSheet")
        self.assertEqual(res_s2["rows"][0]["external_ticket_id"], "S2-TICKET")
        self.assertEqual(res_s2["rows"][0]["stake_minor"], 7550)

        res_idx = S.parse_statement_bytes(xlsx_bytes, "statement.xlsx", sheet=1)
        self.assertEqual(res_idx["sheet_name"], "BonusSheet")

        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(xlsx_bytes, "statement.xlsx", sheet="Missing")
        self.assertEqual(ctx.exception.code, "sheet_not_found")

    def test_xlsx_date1904_system(self):
        # 2026-12-14 in 1904 date system: (date(2026,12,14) - date(1904,1,1)).days = 44908
        days_1904 = (datetime(2026, 12, 14) - datetime(1904, 1, 1)).days
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs>'
            "</styleSheet>"
        )
        ws = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>ticket_id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>date</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>stake</t></is></c></row>'
            f'<row r="2"><c r="A2" t="inlineStr"><is><t>MAC-1</t></is></c>'
            f'<c r="B2" s="1"><v>{days_1904}</v></c><c r="C2"><v>25</v></c></row>'
            "</sheetData></worksheet>"
        )
        xlsx = _build_xlsx([("Sheet1", ws)], styles_xml=styles_xml, date1904=True)
        res = S.parse_statement_bytes(xlsx, "mac1904.xlsx", bookmaker="fortuna")
        self.assertEqual(res["rows"][0]["timestamp_us"], _us(2026, 12, 14, 0, 0, 0))

    def test_xlsx_zip_bomb_and_xxe_rejected(self):
        minimal_ws = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>'
        )
        # 1. Oversized uncompressed payload (highly compressible zeroes -> tiny zip, huge uncompressed)
        bomb_payload = b"0" * (2 * 1024 * 1024)
        bomb_xlsx = _build_xlsx([("Sheet1", minimal_ws)], extra_entries={"xl/media/bomb.bin": bomb_payload})
        self.assertLess(len(bomb_xlsx), 20_000)  # tiny compressed archive!
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(bomb_xlsx, "bomb.xlsx", max_uncompressed_bytes=512 * 1024)
        self.assertEqual(ctx.exception.code, "zip_bomb_detected")

        # 2. Zip bomb inside sheet XML itself (checked during streaming read)
        huge_ws = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + (" " * (3 * 1024 * 1024))
            + "<sheetData/></worksheet>"
        )
        bomb_ws_xlsx = _build_xlsx([("Sheet1", huge_ws)])
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(bomb_ws_xlsx, "ws_bomb.xlsx", max_uncompressed_bytes=1024 * 1024)
        self.assertEqual(ctx.exception.code, "zip_bomb_detected")

        # 3. Too many ZIP entries
        many_entries = {f"xl/dummy/{i}.txt": b"x" for i in range(40)}
        many_xlsx = _build_xlsx([("Sheet1", minimal_ws)], extra_entries=many_entries)
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(many_xlsx, "many.xlsx", max_zip_entries=20)
        self.assertEqual(ctx.exception.code, "zip_bomb_detected")

        # 4. Path traversal inside ZIP
        trav_xlsx = _build_xlsx([("Sheet1", minimal_ws)], extra_entries={"../escape.xml": b"<x/>"})
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(trav_xlsx, "trav.xlsx")
        self.assertEqual(ctx.exception.code, "invalid_xlsx")

        # 5. XXE / DOCTYPE / ENTITY billion-laughs XML rejection (UTF-8, UTF-16LE, UTF-16BE, UTF-32LE)
        xxe_body = (
            '<!DOCTYPE lol [ <!ENTITY e1 "1234567890"> ]>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>ticket_id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>stake</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>&e1;</t></is></c><c r="B2"><v>10</v></c></row>'
            "</sheetData></worksheet>"
        )
        for enc, decl in (
            ("utf-8", "UTF-8"),
            ("utf-16", "UTF-16"),
            ("utf-16-le", "UTF-16LE"),
            ("utf-16-be", "UTF-16BE"),
        ):
            xxe_bytes = f'<?xml version="1.0" encoding="{decl}"?>{xxe_body}'.encode(enc)
            xxe_xlsx = _build_xlsx([("Sheet1", xxe_bytes)])
            with self.assertRaises(S.StatementParseError, msg=f"Failed to block XXE in {enc}") as ctx:
                S.parse_statement_bytes(xxe_xlsx, f"xxe_{enc}.xlsx")
            self.assertEqual(ctx.exception.code, "unsafe_xml")

        # UTF-32 XXE must also be rejected (Expat rejects UTF-32 cleanly before any entity expansion)
        xxe_u32 = f'<?xml version="1.0" encoding="UTF-32"?>{xxe_body}'.encode("utf-32")
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(_build_xlsx([("Sheet1", xxe_u32)]), "xxe_utf32.xlsx")
        self.assertIn(ctx.exception.code, ("unsafe_xml", "invalid_xlsx_xml"))

        # Also block UTF-16 XXE inside xl/sharedStrings.xml
        xxe_ss = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<!DOCTYPE sst [ <!ENTITY bomb "EXPANDED"> ]>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>&bomb;</t></si></sst>"
        ).encode("utf-16")
        xxe_ss_xlsx = _build_xlsx([("Sheet1", minimal_ws)], extra_entries={"xl/sharedStrings.xml": xxe_ss})
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(xxe_ss_xlsx, "xxe_ss_utf16.xlsx")
        self.assertEqual(ctx.exception.code, "unsafe_xml")

        # Legitimate UTF-16 XML without DTD/ENTITY still parses cleanly
        ok_utf16_ws = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>ticket_id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>stake</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>U16-OK</t></is></c><c r="B2"><v>12.5</v></c></row>'
            "</sheetData></worksheet>"
        ).encode("utf-16")
        ok_utf16_xlsx = _build_xlsx([("Sheet1", ok_utf16_ws)])
        ok_res = S.parse_statement_bytes(ok_utf16_xlsx, "ok_utf16.xlsx", bookmaker="fortuna")
        self.assertEqual(ok_res["rows"][0]["external_ticket_id"], "U16-OK")
        self.assertEqual(ok_res["rows"][0]["stake_minor"], 1250)

        # 6. Corrupt non-zip bytes with .xlsx extension
        with self.assertRaises(S.StatementParseError) as ctx:
            S.parse_statement_bytes(b"not a zip file at all", "fake.xlsx")
        self.assertEqual(ctx.exception.code, "invalid_xlsx")


class TestStatementReconciliationAndConfirmation(unittest.TestCase):
    def test_ticket_placement_and_closing_dates_have_distinct_roles(self):
        td = self.enterContext(_tmp_dir())
        ledger, acc, tids = _seed_v2_ledger(Path(td), _us(2026, 12, 15, 10))
        with ledger:
            placed, closed = "2026-12-14 10:00", "2026-12-14 12:00"
            for headers, values in (
                ("datum_podania", placed),
                ("datum_uzavretia", placed),
                ("datum_podania;datum_uzavretia", f"{placed};{closed}"),
                ("Dátum uzavretia;Dátum podania", f"{closed};{placed}"),
                ("datum_podania;datum_uzavretia", f"{placed};{placed}"),
                ("datum_podania;datum_uzavretia", f"{placed};"),
                ("datum_podania;datum_vyhodnotenia", f"{placed};{closed}"),
            ):
                with self.subTest(headers=headers, times=values):
                    raw = (f"ticket_id;{headers};type;odds;status\n"
                           f"FT-1003;{values};bet;2.1;open\n").encode()
                    parsed = S.parse_statement_bytes(raw, "statement.csv", bookmaker="fortuna")
                    preview = S.preview_statement_reconciliation(ledger, bookmaker="fortuna", rows=parsed,
                                                                 account_id=acc)
                    item, = preview["rows"]
                    self.assertEqual(item["classification"], "exact_match")
                    self.assertEqual(item["match_rule"], "external_ticket_id")
                    self.assertEqual(item["ledger_match"]["ticket_id"], tids["open_exact"])
                    self.assertEqual(item["statement"]["timestamp_us"], _us(2026, 12, 14, 10))
                    self.assertEqual(len(preview["balance_snapshots"]), 0)

    def test_full_reconciliation_classification_and_confirm_flow(self):
        now_us = _us(2026, 12, 15, 10, 0, 0)
        with _tmp_dir() as td:
            ledger, acc, tids = _seed_v2_ledger(Path(td), now_us)
            try:
                # Build statement exercising EVERY classification:
                # 1) FT-1001: exact match (won, 50.00, 2.05, 102.50)
                # 2) FT-1002: discrepancy (stake 35.00 vs 30.00, payout 10.00 vs 0.00, status won vs lost, odds 2.00 vs 1.95)
                # 3) FT-1003: exact match (open, 40.00, 2.10)
                # 4) FT-UNK-555: matches unknown_no_ext by stake+time+odds -> discrepancy (submission=unknown!), suggested_attach_external_id="FT-UNK-555"
                # 5) FT-AMBIG-1: matches BOTH ambig_a and ambig_b (stake 20.00, odds 1.90, time 13:05) -> ambiguous!
                # 6) FT-BRAND-NEW: unmatched bet statement row
                # 7) DEP-2026-01: exact cashflow match (+250.00 deposit)
                # 8) FEE-99: unmatched fee cashflow row (-2.50)
                # 9) Balance-only row with -50.00 balance_delta matching unknown ticket stake -> balance_only_row (MUST NOT infer acceptance!)
                # Plus FT-MISSING-1 in ledger (Dec 14 11:00) -> unmatched_ledger!
                csv_bytes = (
                    "Číslo tiketu;Dátum;Typ;Vklad;Kurz;Výhra;Suma;Stav;Zostatok;Zmena zostatku\n"
                    "FT-1001;13.12.2026 14:00;Tiket;50,00;2,05;102,50;;Výherný;;\n"
                    "FT-1002;13.12.2026 15:00;Tiket;35,00;2,00;10,00;;Výherný;;\n"
                    "FT-1003;14.12.2026 10:00;Tiket;40,00;2,10;-;;Otvorený;;\n"
                    "FT-UNK-555;14.12.2026 12:02;Tiket;50,00;2,20;;;Otvorený;;\n"
                    "FT-AMBIG-1;14.12.2026 13:05;Tiket;20,00;1,90;;;Otvorený;;\n"
                    "FT-BRAND-NEW;14.12.2026 14:00;Tiket;15,00;3,10;46,50;;Výherný;;\n"
                    "DEP-2026-01;11.12.2026 10:15;Vklad na účet;;;;250,00;;;\n"
                    "FEE-99;14.12.2026 14:30;Poplatok;;;;-2,50;;;\n"
                    ";14.12.2026 12:00;Zostatok;;;;;;1107,50;-50,00\n"
                ).encode("utf-8")

                parsed = S.parse_statement_bytes(csv_bytes, "fortuna_dec.csv", bookmaker="fortuna")
                with ledger.locked() as db:
                    fp_before_preview = _db_fingerprint(db)

                preview = S.preview_statement_reconciliation(
                    ledger,
                    bookmaker="fortuna",
                    rows=parsed,
                    currency="EUR",
                )

                # Preview MUST be strictly read-only
                with ledger.locked() as db:
                    self.assertEqual(_db_fingerprint(db), fp_before_preview)

                self.assertEqual(preview["preview_id"], S.compute_preview_id(preview))
                self.assertEqual(preview["account"], acc)
                self.assertFalse(preview["policy"]["infer_acceptance_from_balance_delta"])
                self.assertFalse(preview["policy"]["auto_resolve_ambiguous"])

                by_num = {r["row_number"]: r for r in preview["rows"]}
                # Row 2: FT-1001 exact match
                self.assertEqual(by_num[2]["classification"], "exact_match")
                self.assertEqual(by_num[2]["match_rule"], "external_ticket_id")
                self.assertEqual(by_num[2]["diffs"], [])

                # Row 3: FT-1002 discrepancy with concrete field diffs
                self.assertEqual(by_num[3]["classification"], "discrepancy")
                diff_fields = {d["field"]: d for d in by_num[3]["diffs"]}
                self.assertEqual(diff_fields["stake_minor"]["delta_minor"], 500)
                self.assertEqual(diff_fields["payout_minor"]["delta_minor"], 1000)
                self.assertEqual(diff_fields["status"]["statement"], "won")
                self.assertEqual(diff_fields["status"]["ledger"], "lost")
                self.assertIn("odds", diff_fields)

                # Row 4: FT-1003 open exact match
                self.assertEqual(by_num[4]["classification"], "exact_match")

                # Row 5: FT-UNK-555 matched unknown ticket -> discrepancy (NOT exact_match!) and NO attach suggestion (not accepted!)
                self.assertEqual(by_num[5]["classification"], "discrepancy")
                self.assertEqual(by_num[5]["match_rule"], "stake_time_odds_unique")
                self.assertEqual(by_num[5]["ledger_match"]["ticket_id"], tids["unknown_no_ext"])
                self.assertIsNone(by_num[5]["suggested_attach_external_id"])
                self.assertNotIn("attach_external_id", by_num[5]["allowed_actions"])
                self.assertTrue(any(d["field"] == "submission" for d in by_num[5]["diffs"]))

                # Row 6: FT-AMBIG-1 -> ambiguous with 2 candidates, manual confirmation required
                self.assertEqual(by_num[6]["classification"], "ambiguous")
                self.assertTrue(by_num[6]["manual_confirmation_required"])
                self.assertFalse(by_num[6]["auto_resolvable"])
                cand_ids = {c["ticket_id"] for c in by_num[6]["candidates"]}
                self.assertEqual(cand_ids, {tids["ambig_a"], tids["ambig_b"]})

                # Row 7: FT-BRAND-NEW -> unmatched_statement (bet)
                self.assertEqual(by_num[7]["classification"], "unmatched_statement")
                self.assertEqual(by_num[7]["row_kind"], "bet")

                # Row 8: DEP-2026-01 -> exact_match (cashflow)
                self.assertEqual(by_num[8]["classification"], "exact_match")
                self.assertEqual(by_num[8]["match_rule"], "cashflow_reference")

                # Row 9: FEE-99 -> unmatched_statement (fee)
                self.assertEqual(by_num[9]["classification"], "unmatched_statement")
                self.assertEqual(by_num[9]["row_kind"], "fee")

                # Row 10: balance-only row -> balance_only_row, NEVER infers acceptance
                bal_item = by_num[10]
                self.assertEqual(bal_item["classification"], "balance_only_row")
                self.assertTrue(bal_item["informational_only"])
                self.assertFalse(bal_item["can_infer_acceptance"])
                self.assertIsNone(bal_item["ledger_match"])

                # Unmatched ledger: FT-MISSING-1 in range, FT-OLD-001 excluded
                unmatched_tids = {u["ticket_id"] for u in preview["unmatched_ledger_tickets"]}
                self.assertIn(tids["missing_in_range"], unmatched_tids)
                self.assertNotIn(tids["outside_range"], unmatched_tids)

                # Summary counts match
                self.assertEqual(preview["summary"]["exact_match"], 3)
                self.assertEqual(preview["summary"]["discrepancy"], 2)
                self.assertEqual(preview["summary"]["ambiguous"], 1)
                self.assertEqual(preview["summary"]["unmatched_statement"], 2)
                self.assertEqual(preview["summary"]["unmatched_ledger"], 1)
                self.assertEqual(preview["summary"]["balance_only_row"], 1)

                # --- Safety guard checks before confirm ---
                # 1. Refuses to confirm balance_only_row as match or attach external_id
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=preview,
                        selections=[{"row_id": bal_item["row_id"], "action": "acknowledge_match"}],
                    )
                self.assertEqual(ctx.exception.code, "balance_only_forbidden")

                # 2. Refuses to auto-confirm ambiguous row without explicit candidate ticket_id
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=preview,
                        selections=[{"row_id": by_num[6]["row_id"], "action": "attach_external_id"}],
                    )
                self.assertEqual(ctx.exception.code, "manual_selection_required")

                # 2b. Refuses attach_external_id on non-accepted (unknown) tickets (both direct & ambiguous) with ZERO DB mutation!
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=preview,
                        selections=[{"row_id": by_num[5]["row_id"], "action": "attach_external_id"}],
                    )
                self.assertEqual(ctx.exception.code, "not_accepted")
                self.assertEqual(ctx.exception.status, 422)
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=preview,
                        selections=[
                            {
                                "row_id": by_num[6]["row_id"],
                                "action": "attach_external_id",
                                "ticket_id": tids["ambig_a"],
                            }
                        ],
                    )
                self.assertEqual(ctx.exception.code, "not_accepted")
                self.assertEqual(ctx.exception.status, 422)
                with ledger.locked() as db:
                    self.assertEqual(_db_fingerprint(db), fp_before_preview)

                # 3. Refuses tampered preview
                tampered = json.loads(_json(preview))
                tampered["rows"][0]["classification"] = "unmatched_statement"
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=tampered,
                        selections=[{"row_id": by_num[2]["row_id"], "action": "acknowledge_match"}],
                    )
                self.assertEqual(ctx.exception.code, "preview_mismatch")

                # 4. Refuses non-owner actor & confirmed=False
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=preview,
                        selections=[{"row_id": by_num[2]["row_id"], "action": "acknowledge_match"}],
                        actor="guest",
                    )
                self.assertEqual(ctx.exception.status, 403)
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=preview,
                        selections=[{"row_id": by_num[2]["row_id"], "action": "acknowledge_match"}],
                        confirmed=False,
                    )
                self.assertEqual(ctx.exception.code, "confirmation_required")

                # --- Apply explicit operator confirmation ---
                req_id = str(uuid.uuid4())
                selections = [
                    {"row_id": by_num[2]["row_id"], "action": "acknowledge_match", "note": "Overené z výpisu"},
                    {"row_id": by_num[3]["row_id"], "action": "flag_review", "note": "Nesedí vklad ani výhra"},
                    {"row_id": by_num[5]["row_id"], "action": "flag_review", "note": "Overiť prijatie tiketu FT-UNK-555"},
                    {
                        "row_id": by_num[6]["row_id"],
                        "action": "acknowledge_match",
                        "ticket_id": tids["ambig_a"],
                        "note": "Operátor vybral prvý tiket",
                    },
                    {"row_id": by_num[7]["row_id"], "action": "flag_review", "note": "Chýbajúci tiket v evidencii"},
                    {
                        "row_id": preview["unmatched_ledger_tickets"][0]["row_id"],
                        "action": "flag_review",
                        "note": "Tiket chýba vo výpise",
                    },
                    {"row_id": bal_item["row_id"], "action": "ignore", "note": "Len informačný zostatok"},
                ]
                res = S.confirm_statement_bytes(
                    ledger,
                    raw_bytes=csv_bytes,
                    filename="fortuna_dec.csv",
                    bookmaker="fortuna",
                    preview_id=preview["preview_id"],
                    selections=selections,
                    request_id=req_id,
                    now_us=now_us,
                )
                self.assertFalse(res["duplicate"])
                self.assertEqual(res["request_id"], req_id)
                self.assertEqual(res["applied"]["attached_external_ids"], 0)
                self.assertEqual(res["applied"]["reviews_opened"], 4)
                self.assertEqual(res["applied"]["acknowledged"], 2)
                self.assertEqual(res["applied"]["ignored"], 1)

                # Verify DB state & invariants
                with ledger.locked() as db:
                    _assert_v2_conservation(db, [acc], "after_confirm")
                    fp_after_confirm = _db_fingerprint(db)
                    # Unknown tickets NEVER receive external_id or fake acceptance!
                    t5_row = db.execute("SELECT external_id, submission, accepted_minor FROM tickets WHERE id=?", (tids["unknown_no_ext"],)).fetchone()
                    self.assertIsNone(t5_row["external_id"])
                    self.assertEqual(t5_row["submission"], "unknown")
                    self.assertIsNone(t5_row["accepted_minor"])
                    t6a_row = db.execute("SELECT external_id, submission FROM tickets WHERE id=?", (tids["ambig_a"],)).fetchone()
                    t6b_row = db.execute("SELECT external_id, submission FROM tickets WHERE id=?", (tids["ambig_b"],)).fetchone()
                    self.assertIsNone(t6a_row["external_id"])
                    self.assertEqual(t6a_row["submission"], "unknown")
                    self.assertIsNone(t6b_row["external_id"])
                    self.assertEqual(t6b_row["submission"], "unknown")

                # Stateless retry with SAME request_id MUST return duplicate=True & ZERO DB mutation
                replay = S.confirm_statement_bytes(
                    ledger,
                    raw_bytes=csv_bytes,
                    filename="fortuna_dec.csv",
                    bookmaker="fortuna",
                    preview_id=preview["preview_id"],
                    selections=selections,
                    request_id=req_id,
                    now_us=now_us,
                )
                self.assertTrue(replay["duplicate"])
                self.assertEqual(replay["request_id"], req_id)
                with ledger.locked() as db:
                    self.assertEqual(_db_fingerprint(db), fp_after_confirm)

                # Mutated retry with SAME request_id MUST fail 409 idempotency_conflict & ZERO DB mutation
                with self.assertRaises(BetError) as ctx:
                    S.confirm_statement_bytes(
                        ledger,
                        raw_bytes=csv_bytes,
                        filename="fortuna_dec.csv",
                        bookmaker="fortuna",
                        preview_id=preview["preview_id"],
                        selections=[{"row_id": by_num[2]["row_id"], "action": "ignore"}],
                        request_id=req_id,
                        now_us=now_us,
                    )
                self.assertEqual(ctx.exception.code, "idempotency_conflict")
                self.assertEqual(ctx.exception.status, 409)
                with ledger.locked() as db:
                    self.assertEqual(_db_fingerprint(db), fp_after_confirm)

                # Non-dict / malformed confirm_balance_reconcile on replay MUST raise BetError (NEVER AttributeError!)
                for bad_bal, expected_code in (
                    ("NOT_A_DICT", "invalid_request"),
                    (12345, "invalid_request"),
                    (["bad"], "invalid_request"),
                    ({"confirmed": False}, "confirmation_required"),
                    ({"confirmed": True, "reason": 123}, "invalid_request"),
                    ({"confirmed": True, "statement_minor": "bad", "observed_us": now_us}, "invalid_request"),
                ):
                    with self.assertRaises(BetError, msg=f"Failed for {bad_bal!r}") as ctx:
                        S.confirm_statement_bytes(
                            ledger,
                            raw_bytes=csv_bytes,
                            filename="fortuna_dec.csv",
                            bookmaker="fortuna",
                            preview_id=preview["preview_id"],
                            selections=selections,
                            request_id=req_id,
                            confirm_balance_reconcile=bad_bal,
                            now_us=now_us,
                        )
                    self.assertEqual(ctx.exception.code, expected_code)
                    self.assertEqual(ctx.exception.status, 422)
                with ledger.locked() as db:
                    self.assertEqual(_db_fingerprint(db), fp_after_confirm)

                # Compatibility with BetTracker v2 read views (/v2/command & /v2/audit)
                cmd_view = ledger.read("command", {"request_id": req_id})
                self.assertTrue(cmd_view["duplicate"])
                audit_view = ledger.read("audit", {"kind": "statement_reconcile"})
                self.assertEqual(len(audit_view["items"]), 7)
            finally:
                ledger.close()

    def test_balance_freshness_reconcile_never_infers_acceptance(self):
        now_us = _us(2026, 12, 15, 10, 0, 0)
        with _tmp_dir() as td:
            ledger, acc, tids = _seed_v2_ledger(Path(td), now_us)
            try:
                # Compute exact book cash at 2026-12-14 15:00:
                # opening +100000, dep +25000, wd -10000, t1(-5000+10250=+5250), t2(-3000), t3(-4000), t4(-2500), t7(-1500)
                # total = 109250 minor (= 1092.50 EUR)
                obs_str = "14.12.2026 15:00"
                csv_match = f"Dátum;Typ;Zostatok;Zmena zostatku\n{obs_str};Zostatok;1092,50;-50,00\n".encode("utf-8")
                parsed = S.parse_statement_bytes(csv_match, "bal.csv", bookmaker="fortuna")
                preview = S.preview_statement_reconciliation(ledger, bookmaker="fortuna", rows=parsed)

                self.assertEqual(preview["summary"]["balance_only_row"], 1)
                self.assertEqual(len(preview["balance_snapshots"]), 1)
                snap = preview["balance_snapshots"][0]
                self.assertEqual(snap["statement_minor"], 109250)
                self.assertEqual(snap["book_minor"], 109250)
                self.assertTrue(snap["matched"])
                self.assertFalse(snap["can_infer_acceptance"])

                # Confirming explicit balance freshness updates reconciled_us, leaves unknown ticket untouched!
                req_id = str(uuid.uuid4())
                out = S.apply_statement_confirmation(
                    ledger,
                    preview=preview,
                    selections=[],
                    request_id=req_id,
                    confirm_balance_reconcile={
                        "confirmed": True,
                        "row_id": snap["row_id"],
                        "reason": "Výpis Fortuna",
                    },
                    now_us=now_us,
                )
                self.assertTrue(out["balance_reconcile"]["matched"])
                self.assertFalse(out["balance_reconcile"]["can_infer_acceptance"])
                with ledger.locked() as db:
                    _assert_v2_conservation(db, [acc], "balance_reconcile_matched")
                    acc_row = db.execute("SELECT reconciled_us FROM accounts WHERE id=?", (acc,)).fetchone()
                    self.assertEqual(acc_row["reconciled_us"], _us(2026, 12, 14, 15, 0, 0))
                    # Unknown ticket MUST STILL be unknown!
                    t5 = db.execute("SELECT submission FROM tickets WHERE id=?", (tids["unknown_no_ext"],)).fetchone()
                    self.assertEqual(t5["submission"], "unknown")

                # Mismatched balance snapshot opens reconcile_mismatch review, resets reconciled_us=NULL, ZERO fake entries
                csv_mismatch = f"Dátum;Typ;Zostatok;Zmena zostatku\n14.12.2026 16:00;Zostatok;1042,50;-50,00\n".encode("utf-8")
                p2 = S.preview_statement_reconciliation(
                    ledger, bookmaker="fortuna", rows=S.parse_statement_bytes(csv_mismatch, "bal2.csv", bookmaker="fortuna")
                )
                self.assertEqual(p2["balance_snapshots"][0]["difference_minor"], -5000)
                out2 = S.apply_statement_confirmation(
                    ledger,
                    preview=p2,
                    selections=[],
                    confirm_balance_reconcile={
                        "confirmed": True,
                        "row_id": p2["balance_snapshots"][0]["row_id"],
                        "reason": "Výpis s rozdielom",
                    },
                    now_us=now_us,
                )
                self.assertFalse(out2["balance_reconcile"]["matched"])
                self.assertEqual(out2["balance_reconcile"]["difference_minor"], -5000)
                self.assertIsNotNone(out2["balance_reconcile"]["review_id"])
                with ledger.locked() as db:
                    _assert_v2_conservation(db, [acc], "balance_reconcile_mismatch")
                    acc_row = db.execute("SELECT reconciled_us FROM accounts WHERE id=?", (acc,)).fetchone()
                    self.assertIsNone(acc_row["reconciled_us"])
                    # Still zero acceptance inference on unknown ticket!
                    t5 = db.execute("SELECT submission FROM tickets WHERE id=?", (tids["unknown_no_ext"],)).fetchone()
                    self.assertEqual(t5["submission"], "unknown")
            finally:
                ledger.close()

    def test_multiple_statement_rows_pointing_to_same_ticket_and_raw_conn(self):
        now_us = _us(2026, 12, 15, 10, 0, 0)
        with _tmp_dir() as td:
            ledger, acc, tids = _seed_v2_ledger(Path(td), now_us)
            db_path = ledger.path
            ledger.close()

            # Test passing a raw sqlite3.Connection directly (both read & write)
            conn = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                # Two distinct statement rows both match unknown_no_ext (50.00, 2.20, ~12:00) -> BOTH demoted to ambiguous!
                csv_dup = (
                    "ticket_id;datum;vklad;kurz;stav\n"
                    "EXT-DUP-1;14.12.2026 12:01;50,00;2,20;open\n"
                    "EXT-DUP-2;14.12.2026 12:02;50,00;2,20;open\n"
                ).encode("utf-8")
                parsed = S.parse_statement_bytes(csv_dup, "dup.csv", bookmaker="fortuna")
                preview = S.preview_statement_reconciliation(conn, bookmaker="fortuna", rows=parsed)
                self.assertEqual(preview["summary"]["ambiguous"], 2)
                for item in preview["rows"]:
                    self.assertEqual(item["classification"], "ambiguous")
                    self.assertEqual(item["match_rule"], "multiple_statement_rows_same_ticket")
                    self.assertFalse(item["auto_resolvable"])

                # Attach external_id on an ACCEPTED ticket with NULL external_id (e.g. incomplete import)
                # succeeds cleanly, rejects 409 conflict, and refuses non-accepted tickets!
                conn.execute("UPDATE tickets SET external_id=NULL WHERE id=?", (tids["open_exact"],))
                csv_ext = (
                    "ticket_id;datum;vklad;kurz;stav\n"
                    "FT-NEW-ATTACH;14.12.2026 10:01;40,00;2,10;open\n"
                ).encode("utf-8")
                p_ext = S.preview_statement_reconciliation(
                    conn, bookmaker="fortuna", rows=S.parse_statement_bytes(csv_ext, "c.csv", bookmaker="fortuna")
                )
                self.assertEqual(p_ext["rows"][0]["classification"], "exact_match")
                self.assertEqual(p_ext["rows"][0]["ledger_match"]["ticket_id"], tids["open_exact"])
                self.assertEqual(p_ext["rows"][0]["suggested_attach_external_id"], "FT-NEW-ATTACH")

                # Simulate another ticket concurrently claiming FT-NEW-ATTACH before confirm -> 409 external_conflict
                conn.execute("UPDATE tickets SET external_id='FT-NEW-ATTACH' WHERE id=?", (tids["ambig_b"],))
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        conn,
                        preview=p_ext,
                        selections=[{"row_id": p_ext["rows"][0]["row_id"], "action": "attach_external_id"}],
                        now_us=now_us,
                    )
                self.assertEqual(ctx.exception.code, "external_conflict")
                self.assertEqual(ctx.exception.status, 409)

                # Reset ambig_b and confirm cleanly via raw sqlite3.Connection
                conn.execute("UPDATE tickets SET external_id=NULL WHERE id=?", (tids["ambig_b"],))
                ok = S.apply_statement_confirmation(
                    conn,
                    preview=p_ext,
                    selections=[{"row_id": p_ext["rows"][0]["row_id"], "action": "attach_external_id"}],
                    now_us=now_us,
                )
                self.assertEqual(ok["applied"]["attached_external_ids"], 1)

                # Default request_id idempotency (omitting request_id produces deterministic replay)
                ok2 = S.apply_statement_confirmation(
                    conn,
                    preview=p_ext,
                    selections=[{"row_id": p_ext["rows"][0]["row_id"], "action": "attach_external_id"}],
                    now_us=now_us,
                )
                self.assertTrue(ok2["duplicate"])
                self.assertEqual(ok2["request_id"], ok["request_id"])

                # Verify attach_external_id is rejected on EVERY non-accepted submission state
                for bad_sub in ("unknown", "planned", "rejected", "attempted"):
                    conn.execute("UPDATE tickets SET submission=?, external_id=NULL WHERE id=?", (bad_sub, tids["unknown_no_ext"]))
                    csv_na = (
                        "ticket_id;datum;vklad;kurz;stav\n"
                        f"FT-NA-{bad_sub};14.12.2026 12:01;50,00;2,20;open\n"
                    ).encode("utf-8")
                    p_na = S.preview_statement_reconciliation(
                        conn, bookmaker="fortuna", rows=S.parse_statement_bytes(csv_na, "na.csv", bookmaker="fortuna")
                    )
                    self.assertIsNone(p_na["rows"][0]["suggested_attach_external_id"])
                    self.assertNotIn("attach_external_id", p_na["rows"][0]["allowed_actions"])
                    with self.assertRaises(BetError, msg=f"Allowed attach on {bad_sub}") as ctx:
                        S.apply_statement_confirmation(
                            conn,
                            preview=p_na,
                            selections=[{"row_id": p_na["rows"][0]["row_id"], "action": "attach_external_id"}],
                            now_us=now_us,
                        )
                    self.assertEqual(ctx.exception.code, "not_accepted")
                    self.assertIsNone(
                        conn.execute("SELECT external_id FROM tickets WHERE id=?", (tids["unknown_no_ext"],)).fetchone()[0]
                    )
                conn.execute("UPDATE tickets SET submission='unknown' WHERE id=?", (tids["unknown_no_ext"],))

                conn.row_factory = sqlite3.Row
                _assert_v2_conservation(conn, [acc], "raw_conn_after_confirm")
            finally:
                conn.close()

    def test_duplicate_ext_id_weak_match_no_id_csv_and_cashflow_edge_cases(self):
        now_us = _us(2026, 12, 15, 10, 0, 0)
        with _tmp_dir() as td:
            ledger, acc, tids = _seed_v2_ledger(Path(td), now_us)
            try:
                # 1. Duplicate external_ticket_id within the same statement -> both ambiguous
                csv_dup_ext = (
                    "ticket_id;datum;vklad;kurz;vyhra;stav\n"
                    "FT-1001;13.12.2026 14:00;50,00;2,05;102,50;won\n"
                    "FT-1001;13.12.2026 14:00;50,00;2,05;102,50;won\n"
                ).encode("utf-8")
                p_dup = S.preview_statement_reconciliation(
                    ledger, bookmaker="fortuna", rows=S.parse_statement_bytes(csv_dup_ext, "d.csv", bookmaker="fortuna")
                )
                self.assertEqual(p_dup["summary"]["ambiguous"], 2)
                self.assertEqual(p_dup["rows"][0]["match_rule"], "duplicate_external_ticket_id_in_statement")

                # 2. Statement WITHOUT ticket_id column:
                #    - Row 1 matches FT-1001 uniquely by stake+time+odds+payout -> exact_match (medium)
                #    - Row 2 matches FT-1003 ONLY by stake+time (no odds/payout) -> weak -> ambiguous!
                #    - Row 3 matches withdrawal -100.00 on Dec 12 without reference -> exact_match (cashflow)
                csv_no_id = (
                    "Dátum;Typ;Vklad;Kurz;Výhra;Suma;Stav\n"
                    "13.12.2026 14:02;Tiket;50,00;2,05;102,50;;Výherný\n"
                    "14.12.2026 10:05;Tiket;40,00;;;;\n"
                    "12.12.2026 11:30;Výber z účtu;;;;-100,00;\n"
                ).encode("utf-8")
                p_noid = S.preview_statement_reconciliation(
                    ledger, bookmaker="fortuna", rows=S.parse_statement_bytes(csv_no_id, "noid.csv", bookmaker="fortuna")
                )
                self.assertEqual(p_noid["rows"][0]["classification"], "exact_match")
                self.assertEqual(p_noid["rows"][0]["match_rule"], "stake_time_odds_payout_unique")
                self.assertEqual(p_noid["rows"][0]["confidence"], "medium")
                self.assertEqual(p_noid["rows"][0]["ledger_match"]["ticket_id"], tids["won_exact"])

                self.assertEqual(p_noid["rows"][1]["classification"], "ambiguous")
                self.assertEqual(p_noid["rows"][1]["match_rule"], "weak_stake_time_only")
                self.assertFalse(p_noid["rows"][1]["auto_resolvable"])

                self.assertEqual(p_noid["rows"][2]["classification"], "exact_match")
                self.assertEqual(p_noid["rows"][2]["match_rule"], "cashflow_amount_time_unique")

                # 3. Cashflow reference match with amount discrepancy
                csv_cf_diff = (
                    "Referencia;Dátum;Typ;Suma\n"
                    "DEP-2026-01;11.12.2026 10:15;Vklad na účet;260,00\n"
                ).encode("utf-8")
                p_cf = S.preview_statement_reconciliation(
                    ledger, bookmaker="fortuna", rows=S.parse_statement_bytes(csv_cf_diff, "cf.csv", bookmaker="fortuna")
                )
                self.assertEqual(p_cf["rows"][0]["classification"], "discrepancy")
                self.assertEqual(p_cf["rows"][0]["diffs"][0]["field"], "amount_minor")
                self.assertEqual(p_cf["rows"][0]["diffs"][0]["delta_minor"], 1000)

                # 4. Bookmaker with NO account in DB -> clean unmatched preview, flag_review fails closed
                p_no_acc = S.preview_statement_reconciliation(
                    ledger,
                    bookmaker="stake",
                    rows=S.parse_statement_bytes(b"ticket_id,date,stake,odds,status\nS1,2026-12-14 10:00,10.00,2.00,open\n", "s.csv", bookmaker="stake"),
                )
                self.assertIn("no_matching_account", p_no_acc["warnings"])
                self.assertEqual(p_no_acc["summary"]["unmatched_statement"], 1)
                with self.assertRaises(BetError) as ctx:
                    S.apply_statement_confirmation(
                        ledger,
                        preview=p_no_acc,
                        selections=[{"row_id": p_no_acc["rows"][0]["row_id"], "action": "flag_review"}],
                        now_us=now_us,
                    )
                self.assertEqual(ctx.exception.code, "account_required")
            finally:
                ledger.close()

    def test_xlsx_end_to_end_review_resolve_roundtrip_and_balance_retry(self):
        now_us = _us(2026, 12, 15, 10, 0, 0)
        with _tmp_dir() as td:
            ledger, acc, tids = _seed_v2_ledger(Path(td), now_us)
            try:
                # Strict OOXML namespace XLSX with a discrepancy on open FT-1003 + matching balance snapshot
                styles_xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<styleSheet xmlns="http://purl.oclc.org/ooxml/spreadsheetml/main">'
                    '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="22"/></cellXfs>'
                    "</styleSheet>"
                )
                # 2026-12-14 10:00 = 46370 + 10/24; 2026-12-14 15:00 = 46370 + 15/24 = 46370.625
                ws = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<worksheet xmlns="http://purl.oclc.org/ooxml/spreadsheetml/main"><sheetData>'
                    '<row r="1">'
                    '<c r="A1" t="inlineStr"><is><t>ticket_id</t></is></c>'
                    '<c r="B1" t="inlineStr"><is><t>date</t></is></c>'
                    '<c r="C1" t="inlineStr"><is><t>type</t></is></c>'
                    '<c r="D1" t="inlineStr"><is><t>stake</t></is></c>'
                    '<c r="E1" t="inlineStr"><is><t>odds</t></is></c>'
                    '<c r="F1" t="inlineStr"><is><t>payout</t></is></c>'
                    '<c r="G1" t="inlineStr"><is><t>status</t></is></c>'
                    '<c r="H1" t="inlineStr"><is><t>balance</t></is></c>'
                    "</row>"
                    '<row r="2">'
                    '<c r="A2" t="inlineStr"><is><t>FT-1003</t></is></c>'
                    '<c r="B2" s="1"><v>46370.416666666664</v></c>'
                    '<c r="C2" t="inlineStr"><is><t>bet</t></is></c>'
                    '<c r="D2"><v>40</v></c>'
                    '<c r="E2"><v>2.1</v></c>'
                    '<c r="F2"><v>84</v></c>'
                    '<c r="G2" t="inlineStr"><is><t>won</t></is></c>'
                    "</row>"
                    '<row r="3">'
                    '<c r="B3" s="1"><v>46370.625</v></c>'
                    '<c r="C3" t="inlineStr"><is><t>balance</t></is></c>'
                    '<c r="H3"><v>1092.5</v></c>'
                    "</row>"
                    "</sheetData></worksheet>"
                )
                xlsx_bytes = _build_xlsx([("Výpis", ws)], styles_xml=styles_xml)
                parsed = S.parse_statement_bytes(xlsx_bytes, "fortuna_strict.xlsx", bookmaker="fortuna")
                preview = S.preview_statement_reconciliation(ledger, bookmaker="fortuna", rows=parsed)

                self.assertEqual(preview["rows"][0]["classification"], "discrepancy")
                self.assertEqual(preview["rows"][1]["classification"], "balance_only_row")
                bal_snap = preview["balance_snapshots"][0]
                self.assertTrue(bal_snap["matched"])

                # Confirm via stateless confirm_statement_bytes with BOTH flag_review AND balance_reconcile
                req_id = str(uuid.uuid4())
                res1 = S.confirm_statement_bytes(
                    ledger,
                    raw_bytes=xlsx_bytes,
                    filename="fortuna_strict.xlsx",
                    bookmaker="fortuna",
                    preview_id=preview["preview_id"],
                    selections=[{"row_id": preview["rows"][0]["row_id"], "action": "flag_review", "note": "Treba zaúčtovať výhru"}],
                    request_id=req_id,
                    confirm_balance_reconcile={"confirmed": True, "row_id": bal_snap["row_id"], "reason": "XLSX výpis"},
                    now_us=now_us,
                )
                self.assertFalse(res1["duplicate"])
                rev_id = res1["applied"]["details"][0]["review_id"]
                self.assertIsNotNone(rev_id)
                self.assertTrue(res1["balance_reconcile"]["matched"])

                with ledger.locked() as db:
                    fp = _db_fingerprint(db)

                # Retry identical confirm_statement_bytes (with confirm_balance_reconcile!) -> duplicate=True!
                res2 = S.confirm_statement_bytes(
                    ledger,
                    raw_bytes=xlsx_bytes,
                    filename="fortuna_strict.xlsx",
                    bookmaker="fortuna",
                    preview_id=preview["preview_id"],
                    selections=[{"row_id": preview["rows"][0]["row_id"], "action": "flag_review", "note": "Treba zaúčtovať výhru"}],
                    request_id=req_id,
                    confirm_balance_reconcile={"confirmed": True, "row_id": bal_snap["row_id"], "reason": "XLSX výpis"},
                    now_us=now_us,
                )
                self.assertTrue(res2["duplicate"])
                with ledger.locked() as db:
                    self.assertEqual(_db_fingerprint(db), fp)

                # Resolve the opened statement review via standard BetTracker v2 resolve_review command!
                op3_id = res1["applied"]["details"][0]["op_id"]
                op3 = ledger.read("operations", {"id": op3_id})["items"][0]
                self.assertEqual(op3["state"], "recovery_required")
                t3 = op3["tickets"][0]
                acc_ver = next(a["version"] for a in ledger.read("overview")["accounts"] if a["id"] == acc)
                ledger.apply(
                    "owner",
                    _req(
                        "resolve_review",
                        {
                            "review": rev_id,
                            "reason": "Skontrolované operátorom",
                            "evidence": {"type": "account_statement", "reference": "rev-ok-1", "at_us": now_us},
                        },
                        op=op3["version"],
                        ticket=t3["version"],
                        accounts={acc: acc_ver},
                    ),
                )
                op3_after = ledger.read("operations", {"id": op3_id})["items"][0]
                self.assertEqual(op3_after["state"], "all_accepted")
                with ledger.locked() as db:
                    _assert_v2_conservation(db, [acc], "after_resolve_statement_review")
            finally:
                ledger.close()

    def test_scientific_exponent_overflow_graceful_csv_and_xlsx(self):
        """P1-2 regression: huge scientific exponents in stake/odds produce graceful parse_ok=False errors."""
        csv_raw = (
            "ticket_id;stake;odds;payout;status;timestamp\n"
            "T-BIG1;1e9999999;1e9999999;10.00;won;2026-12-15 10:00\n"
            "T-BIG2;1e50000;1e50000;10.00;won;2026-12-15 10:05\n"
            "T-NEG;1e-9999999;1e-9999999;0.00;lost;2026-12-15 10:10\n"
            "T-OK;10.00;2.00;20.00;won;2026-12-15 10:15\n"
        ).encode("utf-8")
        parsed_csv = S.parse_statement_bytes(csv_raw, "overflow.csv", bookmaker="fortuna")
        self.assertEqual(len(parsed_csv["rows"]), 4)
        for bad_row in parsed_csv["rows"][:3]:
            self.assertFalse(bad_row["parse_ok"], bad_row)
            self.assertTrue(bad_row["errors"], bad_row)
            self.assertIsNone(bad_row["stake_minor"])
            self.assertIsNone(bad_row["odds"])
        self.assertTrue(parsed_csv["rows"][3]["parse_ok"])
        self.assertEqual(parsed_csv["rows"][3]["stake_minor"], 1000)
        self.assertEqual(parsed_csv["rows"][3]["odds"], "2")

        # XLSX numeric cells with huge scientific exponents (<c t="n"><v>1e9999999</v></c>)
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>ticket_id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>stake</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>odds</t></is></c>'
            '<c r="D1" t="inlineStr"><is><t>status</t></is></c>'
            '</row>'
            '<row r="2">'
            '<c r="A2" t="inlineStr"><is><t>X-BIG1</t></is></c>'
            '<c r="B2"><v>1e9999999</v></c>'
            '<c r="C2"><v>1e9999999</v></c>'
            '<c r="D2" t="inlineStr"><is><t>won</t></is></c>'
            '</row>'
            '<row r="3">'
            '<c r="A3" t="inlineStr"><is><t>X-BIG2</t></is></c>'
            '<c r="B3"><v>1e50000</v></c>'
            '<c r="C3"><v>1e50000</v></c>'
            '<c r="D3" t="inlineStr"><is><t>won</t></is></c>'
            '</row>'
            '</sheetData></worksheet>'
        ).encode("utf-8")
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ).encode("utf-8")
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>'
        ).encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        parsed_xlsx = S.parse_statement_bytes(buf.getvalue(), "overflow.xlsx", bookmaker="fortuna")
        self.assertEqual(len(parsed_xlsx["rows"]), 2)
        for bad_row in parsed_xlsx["rows"]:
            self.assertFalse(bad_row["parse_ok"], bad_row)
            self.assertIsNone(bad_row["stake_minor"])
            self.assertIsNone(bad_row["odds"])
            self.assertTrue(any("overflow" in e for e in bad_row["errors"]), bad_row["errors"])

    def test_module_has_zero_network_or_third_party_imports(self):
        import ast

        mod_path = Path(S.__file__)
        tree = ast.parse(mod_path.read_text(encoding="utf-8"))
        forbidden = {
            "urllib", "http", "socket", "ssl", "requests", "httpx", "aiohttp",
            "openpyxl", "pandas", "xlrd", "playwright", "selenium", "subprocess",
        }
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & forbidden, set(), f"Forbidden imports found: {imported & forbidden}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
