"""python -m surebet.inspector [--port 8790] [--export URL ...] [--only-export] [--history-dir DIR]
                              [--ingest-port 8791] [--producers FILE] [--family BK=RODINA ...]
python -m surebet.inspector producers add|rotate|update|remove|list|family …

Spustí zjednotený dashboard kurzov na http://127.0.0.1:8790. Číta exporty /odds/v1 lokálnych zberačov
(scanner s INGEST_SERVE=1, `python -m surebet.ingestion serve`, receiver rozšírenia, devsource) a prijíma
dávky od vzdialených scraper serverov (`python -m surebet.ingestion publish`) na 127.0.0.1:8791 – sám nič
nezbiera. História zmien je na disku, samostatná pre každú stávkovku (SQLite v --history-dir).
Návod: docs/unified-odds-dashboard.md, docs/odds-inspector.md.
"""
from __future__ import annotations

import argparse
import gc
import logging
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
from .. import config
from ..ingestion.transport.proxy import ENV_PROXIES_FILE, ProxyConfigStore, register_proxy_routes
from ..proxy_probe import inspector_probe
from ..match_profiles import ProfileStore
from ..review_queue import ReviewQueue, register_review_routes
from .arb import ArbSearch
from .arb_history import ArbHistory
from .archive_writer import ArchiveWriter
from .collection_routes import register_collection_routes
from .outages import OutageMonitor, register_outage_routes
from .overlap_export import OverlapProducer, register_overlap_route
from .revalidator import ArbRevalidator
from .history import MIN_FREE_MB, RETAIN_DAYS, RETAIN_MB
from .fleet import MAX_LANES, MAX_STREAMS, Fleet
from .hub import Hub, Endpoint, enabled_from_config, endpoints_from_config
from .ingest import make_ingest_server
from .producers import BOOKMAKER_RE, ProducersFile
from .ops import OpsMonitor, parse_ops, parse_ops_files, redact_url
from .server import RouteRegistry, make_server, validate_operator_origin

def _loopback_host(value: str) -> bool:
    return value in ("127.0.0.1", "localhost", "::1")


def _arb_search_running(arb) -> bool:
    """Lock-free, zero-I/O fail-closed probe of the real ArbSearch worker."""
    if arb is None or getattr(arb, "running", False) is not True:
        return False
    if getattr(arb, "_worker_stopping", False) is True:
        return False
    thread = getattr(arb, "_thread", None)
    if thread is not None and not thread.is_alive():
        return False
    if isinstance(arb, ArbSearch) and (thread is None or not thread.is_alive()):
        return False
    ram_blocked = getattr(arb, "_archive_ram_blocked", None)
    if callable(ram_blocked):
        try:
            if ram_blocked():
                return False
        except Exception:
            return False
    return True


def _setup_bettracker(args, routes, operator_origin, host, log, arb):
    """Nepovinný BetTracker v2 (§11/§13). Vracia (coordinator | None, enabled).

    Samostatný zápis je povolený, ale žiadna nová expozícia bez dennej zálohy:
    bez --bettracker-backups zostáva karta „nedostupná na novú expozíciu“ —
    rozhoduje o tom Mainov koordinátor (3 príznaky povoľujú len evidenciu
    známych faktov). Zlyhanie štartu = finančný modul nedostupný, Classic beží.
    """

    bt_db = Path(args.bettracker_db) if args.bettracker_db else None
    bt_state = Path(args.bettracker_scanner_state) if args.bettracker_scanner_state else None
    bt_auth = Path(args.bettracker_auth_file) if args.bettracker_auth_file else None
    bt_backups = Path(args.bettracker_backups) if args.bettracker_backups else None
    supplied = (bt_db, bt_state, bt_auth)
    if any(p is not None for p in (*supplied, bt_backups)) and not all(p is not None for p in supplied):
        raise ValueError("--bettracker-db, --bettracker-scanner-state a "
                         "--bettracker-auth-file musia ísť vždy spolu")
    if bt_db is None:
        return None, False
    from .bettracker import Coordinator, register_bettracker_routes
    from .redesign.bettracker_store import Ledger

    if not operator_origin:
        raise ValueError("BetTracker vyžaduje --operator-origin")
    if not _loopback_host(host):
        raise ValueError("BetTracker vyžaduje loopback bind (--host)")
    store = None
    coordinator = None
    try:
        store = Ledger(bt_db, backup_dir=bt_backups)
        guard = lambda: routes.get_handler("/api/collection")({}, {})
        coordinator = Coordinator(store, arb, bt_state, guard, time.time)
        coordinator.start()
    except Exception as e:
        log.warning("BetTracker nedostupný (%s)", type(e).__name__)
        for obj in (coordinator, store):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        return None, False
    try:
        register_bettracker_routes(routes, coordinator, operator_origin, bt_auth)
    except BaseException:
        # Registrácia môže zlyhať až po štarte nedaemonovej údržby.
        # Nedovoľ štart s neúplnými routami ani zabudnutým zámkom.
        coordinator.close()
        raise
    log.info("BetTracker v2: MANUAL, zálohy %s", "nastavené" if bt_backups else "vypnuté (len evidencia faktov)")
    return coordinator, True


class _PilotRuntimeHandle:
    """Backwards-compatible handle returned by `_setup_pilot` (supports `.close()` and `PilotStore` delegation)."""

    def __init__(self, *, store, journal=None, dispatcher=None, session_keeper=None, engine=None, arb=None, exec_client=None) -> None:
        self.store = store
        self.journal = journal
        self.dispatcher = dispatcher
        self.session_keeper = session_keeper
        self.engine = engine
        self._arb = arb
        self._exec_client = exec_client

    def __getattr__(self, name: str):
        return getattr(self.store, name)

    def close(self) -> None:
        if self.session_keeper is not None:
            try:
                self.session_keeper.stop(timeout=5.0)
            except Exception:
                pass
            self.session_keeper = None
        if self.dispatcher is not None:
            try:
                if self._arb is not None and getattr(self._arb, "pilot_dispatcher", None) is self.dispatcher:
                    self._arb.pilot_dispatcher = None
                self.dispatcher.stop(timeout=5.0)
            except Exception:
                pass
            self.dispatcher = None
        if self._exec_client is not None:
            td_fn = getattr(self._exec_client, "warm_teardown", None)
            if callable(td_fn):
                try:
                    td_fn(reason="inspector_shutdown", timeout_sec=5.0)
                except Exception:
                    pass
            self._exec_client = None
        if self.journal is not None:
            try:
                self.journal.close()
            except Exception:
                pass
            self.journal = None
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass
            self.store = None


def _pilot_state_path(args) -> Path:
    """Keep the production writer on the authority's original WAL, without migrating any files."""
    from ..execution.pilot_authority import STORE

    history = Path(args.history_dir)
    configured = args.pilot_state_db or os.environ.get("SUREBET_PILOT_STATE_DB")
    default = history / "pilot" / "pilot_state.sqlite3"
    if history.absolute() != STORE.parents[1] / "history":
        return Path(configured) if configured else default
    if configured and Path(configured) != STORE:
        raise ValueError("Produkčná DB pilota sa nezhoduje s čítačom rezervácií.")
    if any(os.path.lexists(str(default) + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
        raise ValueError("Pred spustením pilota over pôvod druhej DB a jej súborov.")
    return STORE


def _setup_pilot(args, routes, operator_origin, host, log, bettracker_enabled, bettracker=None, arb=None):
    """Nepovinné autentifikované API mikro-pilota (`/api/pilot/*`) + izolované vykonávanie (R21.3).

    Striktné pravidlo: registruje sa VÝHRADNE pri aktívnom BetTracker v2 auth
    (`--bettracker-auth-file` + `--operator-origin` + loopback `--host`).
    Pri štarte vždy nuluje `live_enabled=False` (reset_live_on_boot=True).
    """
    explicit = any(
        getattr(args, name, None) is not None
        for name in (
            "pilot_state_db",
            "pilot_audit_dir",
            "pilot_session_socket",
            "pilot_audit_socket",
            "pilot_exec_socket",
        )
    )
    bt_auth = Path(args.bettracker_auth_file) if args.bettracker_auth_file else None
    if explicit and (not bettracker_enabled or bt_auth is None or not operator_origin or not _loopback_host(host)):
        raise ValueError(
            "Pilot API vyžaduje BetTracker auth (--bettracker-auth-file), "
            "--operator-origin a loopback bind (--host)"
        )
    if not bettracker_enabled or bt_auth is None or not operator_origin or not _loopback_host(host):
        return None

    try:
        pilot_db = _pilot_state_path(args)
    except ValueError:
        # No writer, dispatcher, keeper or pilot routes until the operator
        # establishes which state is authoritative. Inspector can still run.
        log.error("Pilot je vypnutý: nejednoznačná databáza rezervácií. Over konfiguráciu a pôvod súborov.")
        return None
    pilot_journal_db = os.path.join(os.path.dirname(os.path.abspath(pilot_db)), "pilot_journal.sqlite3")
    pilot_audit_sock = getattr(args, "pilot_audit_socket", None) or os.environ.get("SUREBET_PILOT_AUDIT_SOCKET")
    pilot_audit_dir = (
        args.pilot_audit_dir
        or os.environ.get("SUREBET_PILOT_AUDIT_DIR")
        or "/var/lib/surebet-phase-b/audit"
    )
    pilot_sock = args.pilot_session_socket or os.environ.get("SUREBET_PILOT_SESSION_SOCKET")
    pilot_exec_sock = getattr(args, "pilot_exec_socket", None) or os.environ.get("SUREBET_PILOT_EXEC_SOCKET")

    store = None
    journal = None
    dispatcher = None
    session_keeper = None
    try:
        import threading as _threading

        from ..execution.journal import ExecutionJournal
        from ..execution.pilot_engine import PilotEngine
        from ..execution.pilot_exec_bridge import (
            PilotArbDispatcher,
            UnixSocketBookmakerAdapter,
            UnixSocketExecAuditStore,
            UnixSocketExecClient,
        )
        from ..execution.pilot_session_keeper import PilotSessionKeeper
        from ..execution.pilot_store import PilotStore
        from .pilot_routes import UnixSocketAuditReader, UnixSocketSessionBridge, register_pilot_routes

        store = PilotStore(pilot_db, reset_live_on_boot=True)
        journal = ExecutionJournal(pilot_journal_db)
        if pilot_audit_sock:
            audit_reader = UnixSocketAuditReader(pilot_audit_sock)
        else:
            from ..execution.pilot_audit import PilotAuditStore

            audit_reader = PilotAuditStore(pilot_audit_dir)

        exec_client = UnixSocketExecClient(pilot_exec_sock) if pilot_exec_sock else None
        if exec_client is not None:
            engine_audit_store = UnixSocketExecAuditStore(
                exec_client,
                audit_root=pilot_audit_dir,
                audit_reader=audit_reader,
            )
            fortuna_adapter = UnixSocketBookmakerAdapter("FortunaSK", exec_client)
            nike_adapter = UnixSocketBookmakerAdapter("NikeSK", exec_client)
        else:
            from ..execution.pilot_audit import PilotAuditStore

            engine_audit_store = (
                audit_reader
                if hasattr(audit_reader, "start_attempt")
                else UnixSocketExecAuditStore(None, audit_root=pilot_audit_dir, audit_reader=audit_reader)
            )
            fortuna_adapter = None
            nike_adapter = None

        ledger_bridge = None
        if bettracker is not None:
            try:
                from ..execution.pilot_ledger import PilotLedgerBridge

                ledger_bridge = PilotLedgerBridge(bettracker)
            except Exception as lb_exc:
                log.warning("Pilot BetTracker bridge nedostupný (%s)", type(lb_exc).__name__)

        bridge = UnixSocketSessionBridge(pilot_sock) if pilot_sock else None
        pilot_tg = None
        try:
            from ..execution.pilot_telegram import PilotTelegramNotifier

            cand_tg = PilotTelegramNotifier.from_env()
            if getattr(cand_tg, "enabled", False):
                pilot_tg = cand_tg
        except Exception as tg_exc:
            log.warning("Pilot Telegram notifikátor nedostupný (%s)", type(tg_exc).__name__)

        session_lock = _threading.Lock()
        if bridge is not None:
            session_keeper = PilotSessionKeeper(
                store,
                bridge,
                exec_client=exec_client,
                telegram_notifier=pilot_tg,
                session_lock=session_lock,
            )

        engine = PilotEngine(
            store=store,
            journal=journal,
            audit_store=engine_audit_store,
            fortuna_adapter=fortuna_adapter,
            nike_adapter=nike_adapter,
            ledger_bridge=ledger_bridge,
            telegram_notifier=pilot_tg,
            session_keeper=session_keeper,
            exec_client=exec_client,
        )
        register_pilot_routes(
            routes,
            engine,
            operator_origin,
            bt_auth,
            session_bridge=bridge,
            session_keeper=session_keeper,
            session_lock=session_lock,
            audit_reader=audit_reader,
            telegram_notifier=pilot_tg,
            exec_client=exec_client,
            dispatcher_running=lambda: (
                dispatcher is not None and arb is not None
                and arb.pilot_dispatcher is dispatcher and dispatcher.is_running()
            ),
            search_running=lambda: _arb_search_running(arb),
        )
        if session_keeper is not None:
            session_keeper.start()
        if exec_client is not None and arb is not None:
            dispatcher = PilotArbDispatcher(engine)
            dispatcher.start()
            arb.pilot_dispatcher = dispatcher
    except Exception as e:
        log.warning("Pilot API nedostupné (%s)", type(e).__name__)
        if session_keeper is not None:
            try:
                session_keeper.stop()
            except Exception:
                pass
        if dispatcher is not None:
            try:
                dispatcher.stop()
            except Exception:
                pass
        if journal is not None:
            try:
                journal.close()
            except Exception:
                pass
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        return None
    log.info(
        "Pilot API: registrované (live_enabled=False pri štarte; exec_broker=%s; dispatcher=%s; keeper=%s)",
        "zapnutý" if pilot_exec_sock else "vypnutý",
        "aktívny" if dispatcher is not None else "vypnutý",
        "aktívny" if session_keeper is not None else "vypnutý",
    )
    return _PilotRuntimeHandle(
        store=store,
        journal=journal,
        dispatcher=dispatcher,
        session_keeper=session_keeper,
        engine=engine,
        arb=arb,
        exec_client=exec_client,
    )



def _interrupt(*_):
    raise KeyboardInterrupt


def _startup_archive_replay(writer, journal_path, drain_pending) -> None:
    """Poradový štart: intent-only incorrect-match terminály (originálny
    run/meta) MUSIA prebehnúť PRED generickou interrupted recovery markera —
    inak recovery uzavrie epizódu ako `interrupted` a operátorovo `rejected`
    by zmizlo. Gate sa drží (hold_recovery) PRED akýmkoľvek drenážou a
    uvoľní len keď probe (`has_unarchived`) nepotvrdí žiadny nearchivovaný
    intent; chyba probe = fail-closed (gate ostáva). Review-pending riadky
    (archived=1) recovery neblokujú. Volajúci je zodpovedný za opakovanie
    drainu, kým gate drží (`flush` medzitým nikdy marker neaplikuje)."""
    from .incorrect_match_journal import IncorrectMatchJournal
    log = logging.getLogger("surebet.inspector")
    if not writer.recovery_held and getattr(writer, "_startup_gate_done", False):
        writer.flush()                       # gate už raz uvoľnená: len obyčajný replay, žiadny re-drain
        return
    if not writer.recovery_held:
        writer.hold_recovery()
    # Journal mutations require an empty RAM queue. Promote it while the
    # interrupted marker is fenced; otherwise both gates wait on each other.
    writer.flush()
    try:
        drain_pending()
    except Exception:
        log.exception("Štartový replay incorrect-match journalu zlyhal; journal ostáva pending.")
    try:
        blocked = IncorrectMatchJournal.has_unarchived_at_path(journal_path)
    except Exception:
        log.exception("Probe incorrect-match journalu zlyhal — recovery ostáva fail-closed odsunutá.")
        blocked = True
    if blocked:
        log.error("Incorrect-match journal má nearchivovaný intent — interrupted recovery je "
                  "odložená, kým sa terminál originálnej transakcie nezarchívuje.")
        return
    writer.release_recovery()
    writer.recover()
    writer._startup_gate_done = True


def _archive_replay(writer, stopped, interval=3.0, journal_path=None, drain_pending=None):
    # História musí dobehnúť aj po reštarte, keď operátor hľadanie ešte nespustil.
    while not stopped.wait(interval):
        try:
            if journal_path is not None and drain_pending is not None and writer.recovery_held:
                _startup_archive_replay(writer, journal_path, drain_pending)
            else:
                writer.flush()
        except Exception:
            logging.getLogger("surebet.inspector").exception("Prehratie histórie zlyhalo; fronta ostáva na ďalší pokus.")


def _families(pairs: list[str]) -> dict[str, str]:
    out = {}
    for p in pairs:
        bk, _, fam = p.partition("=")
        if not (BOOKMAKER_RE.match(bk) and BOOKMAKER_RE.match(fam)):
            raise SystemExit(f"--family {p!r}: očakávané STÁVKOVKA=RODINA")
        out[bk] = fam
    return out


def _producers(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.inspector producers",
                                 description="Správa producentov (tokeny sa ukladajú len ako SHA-256).")
    ap.add_argument("--producers", default="dashboard_producers.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add", help="nový producent; vypíše token (len raz)")
    p.add_argument("name")
    p.add_argument("--bookmakers", required=True, help="povolené stávkovky oddelené čiarkou, alebo *")
    p.add_argument("--priority", type=int, default=0)
    p = sub.add_parser("rotate", help="nový token (starý prestane platiť hneď)")
    p.add_argument("name")
    p = sub.add_parser("update")
    p.add_argument("name")
    p.add_argument("--bookmakers")
    p.add_argument("--priority", type=int)
    p = sub.add_parser("remove")
    p.add_argument("name")
    sub.add_parser("list")
    p = sub.add_parser("family", help="autoritatívna rodina stávkovky, ktorú register nepozná (bez RODINY = zmazať)")
    p.add_argument("bookmaker")
    p.add_argument("family", nargs="?")
    a = ap.parse_args(argv)
    pf = ProducersFile(a.producers)
    split = (lambda v: [x.strip() for x in v.split(",") if x.strip()])
    if a.cmd in ("add", "rotate"):
        token = pf.add(a.name, split(a.bookmakers), a.priority) if a.cmd == "add" else pf.rotate(a.name)
        print(f"Producent {a.name}: token (zobrazí sa len teraz, ulož ho na server ako PUBLISH_TOKEN):\n{token}")
    elif a.cmd == "update":
        pf.update(a.name, split(a.bookmakers) if a.bookmakers is not None else None, a.priority)
    elif a.cmd == "remove":
        pf.remove(a.name)
    elif a.cmd == "family":
        if a.family is not None and not BOOKMAKER_RE.match(a.family):
            raise SystemExit("neplatná rodina")
        pf.set_family(a.bookmaker, a.family)
    if pf.error:
        raise SystemExit(f"{a.producers}: {pf.error}")
    for name, p in sorted(pf.producers().items()):
        print(f"{name:20} priorita {p.get('priority', 0):3}  stávkovky {', '.join(p['bookmakers'])}")
    for bk, fam in sorted(pf.families().items()):
        print(f"rodina {bk} = {fam}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if args[:1] == ["producers"]:
        return _producers(args[1:])
    ap = argparse.ArgumentParser(prog="python -m surebet.inspector", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--export", action="append", default=[], metavar="URL",
                    help="ďalší export /odds/v1 (napr. zberač z inej vetvy); dá sa opakovať")
    ap.add_argument("--only-export", action="store_true",
                    help="ignorovať BOOKMAKERS/INGEST_REMOTE z .env a čítať len --export")
    ap.add_argument("--history-dir", default="inspector_history",
                    help="adresár histórie zmien (jeden SQLite súbor na stávkovku); predvolene ./inspector_history")
    ap.add_argument("--retain-days", type=float, default=RETAIN_DAYS,
                    help=f"história staršia ako toľko dní sa maže (predvolene {RETAIN_DAYS:g}; 0 = bez časového limitu)")
    ap.add_argument("--retain-mb", type=float, default=RETAIN_MB,
                    help=f"strop histórie jednej stávkovky v MB; platí, čo nastane skôr – dni alebo MB "
                         f"(predvolene {RETAIN_MB:g}; 0 = bez limitu veľkosti)")
    ap.add_argument("--min-free-mb", type=float, default=MIN_FREE_MB,
                    help=f"pod toľko MB voľného miesta na disku sa história nezapisuje, nič sa nemaže "
                         f"(predvolene {MIN_FREE_MB:g}; 0 = vypnuté)")
    ap.add_argument("--family", action="append", default=[], metavar="BK=RODINA",
                    help="autoritatívna rodina stávkovky, ktorú register nepozná (arbitráž inak stávkovku vyradí)")
    ap.add_argument("--no-ingest", action="store_true", help="neprijímať dávky od vzdialených serverov")
    ap.add_argument("--export-timeout", type=float, default=5.0,
                    help="časový limit jedného čítania exportu /odds/v1 v sekundách (predvolene 5; pri pomalej bráne vyššie)")
    ap.add_argument("--ops", action="append", default=[], metavar="MENO=URL",
                    help="JSON statusový endpoint na prevádzkový monitoring (napr. brána /api/status); dá sa opakovať")
    ap.add_argument("--ops-file", action="append", default=[], metavar="MENO=SÚBOR",
                    help="lokálny JSON stav producenta (napr. ingest_status.json) na adaptívne tempo zberu; "
                         "do API ide len sanitizovaný snapshot; dá sa opakovať")
    ap.add_argument("--ops-export", action="append", default=[], metavar="MENO=URL",
                    help="viaže metriky --ops-file na konkrétny kurzový export; dá sa opakovať")
    ap.add_argument("--host-status", default=None, metavar="SÚBOR",
                    help="súbor host monitora (schéma surebet-host-status/1)")
    ap.add_argument("--collection-socket", default=os.environ.get("SUREBET_COLLECTION_SOCKET"),
                    metavar="SOCKET", help="root broker produkčného ovládania PREMATCH (predvolene vypnutý)")
    ap.add_argument("--ingest-host", default="127.0.0.1",
                    help="adresa príjmu; mimo 127.0.0.1 len s --tls-cert/--tls-key (odporúčané: SSH tunel)")
    ap.add_argument("--ingest-port", type=int, default=8791)
    ap.add_argument("--producers", default="dashboard_producers.json", help="súbor producentov (tokeny, povolenia)")
    ap.add_argument("--tls-cert")
    ap.add_argument("--tls-key")
    ap.add_argument("--max-body-mb", type=float, default=64.0)
    ap.add_argument("--max-books", type=int, default=MAX_LANES, help="strop aktívnych stávkoviek (push dráh)")
    ap.add_argument("--max-streams", type=int, default=MAX_STREAMS, help="strop prúdov na inštanciu producenta")
    ap.add_argument("--overlap-file", default=None, metavar="SÚBOR",
                    help="atómový výstupný súbor pre surebet-overlap/1 (predvolene v --history-dir/overlap.json)")
    ap.add_argument("--review-db", default=None, metavar="SÚBOR",
                    help="SQLite databáza pre jednotnú 3-kategóriovú Review Queue")
    ap.add_argument("--proxies-file", default=None, metavar="SÚBOR",
                    help="centrálny súbor per-bookmaker proxy konfigurácie (predvolene --history-dir/proxies.json)")
    ap.add_argument("--operator-origin", default=None, metavar="ORIGIN",
                    help="presný lokálny pôvod operátorskej stránky (napr. http://127.0.0.1:8790); "
                         "predvolene vypnutá")
    ap.add_argument("--bettracker-db", default=None, metavar="SÚBOR",
                    help="SQLite kniha BetTrackera v2 (MANUAL); vyžaduje súčasne "
                         "--bettracker-scanner-state a --bettracker-auth-file")
    ap.add_argument("--bettracker-scanner-state", default=None, metavar="SÚBOR",
                    help="lokálny finálny stav Scannera pre dvojitú bránu BetTrackera")
    ap.add_argument("--bettracker-auth-file", default=None, metavar="SÚBOR",
                    help="súbor 0600 len s SHA-256 hex kľúča vlastníka (nikdy samotný kľúč)")
    ap.add_argument("--bettracker-backups", default=None, metavar="ADRESÁR",
                    help="súkromný adresár pre zálohy BetTrackera (napr. šifrovaný mount mimo disku); "
                         "bez neho BetTracker povoľuje len evidenciu známych faktov, nie novú expozíciu")
    ap.add_argument("--pilot-state-db", default=None, metavar="SÚBOR",
                    help="SQLite stav R21 mikro-pilota (vyžaduje aktívny BetTracker auth)")
    ap.add_argument("--pilot-audit-dir", default=None, metavar="ADRESÁR",
                    help="adresár forenzných auditov mikro-pilota (len na čítanie cez /api/pilot/audits)")
    ap.add_argument("--pilot-session-socket", default=None, metavar="SOCKET",
                    help="lokálny AF_UNIX broker pre VNC login / check-session / logout-profile")
    ap.add_argument("--pilot-audit-socket", default=None, metavar="SOCKET",
                    help="lokálny AF_UNIX broker na čítanie forenzných auditov mikro-pilota")
    ap.add_argument("--pilot-exec-socket", default=None, metavar="SOCKET",
                    help="lokálny AF_UNIX broker pre izolované vykonávanie (surebet-exec)")
    a = ap.parse_args(args)
    try:
        operator_origin = validate_operator_origin(a.operator_origin) if a.operator_origin is not None else None
    except ValueError as e:
        ap.error(f"--operator-origin: {e}")
    if config.GC_FULL_SEC:
        g0, g1, g2 = gc.get_threshold()
        # Zriediť prechody pri dekódovaní dávok a potlačiť spontánne gen2 pauzy na veľkej pamäti
        # (riadený `gc.collect()` beží mimo ticku v `ArbSearch._loop` / `Hub._maintain`, rovnako ako Scanner).
        gc.set_threshold(150_000 if (a.only_export and g0 == 700) else g0,
                         max(g1, 25), max(g2, 1_000_000))
    elif a.only_export and gc.get_threshold()[0] == 700:
        # Zriediť prechody pri dekódovaní dávok, všetky generácie ostávajú automatické.
        gc.set_threshold(150_000, *gc.get_threshold()[1:])
    if a.only_export:
        endpoints = [Endpoint(u.rstrip("/"), "--export", config.INGEST_REMOTE_TOKEN) for u in dict.fromkeys(a.export)]
        enabled = enabled_from_config(central_only=True)
    else:
        endpoints, enabled = endpoints_from_config(a.export), enabled_from_config()
    pairs = parse_ops(a.ops)
    file_pairs = parse_ops_files(a.ops_file)
    ops_exports = parse_ops(a.ops_export)
    if any(name not in dict(file_pairs) or url.rstrip("/") not in {ep.url for ep in endpoints}
           for name, url in ops_exports) or len(dict(ops_exports)) != len(ops_exports):
        ap.error("--ops-export musí jednoznačne spájať nakonfigurovaný --ops-file a kurzový export")
    ops = OpsMonitor(pairs, a.host_status, timeout=a.export_timeout, ops_files=file_pairs)
    hub = Hub(endpoints, enabled, history_dir=a.history_dir, retain_days=a.retain_days, retain_mb=a.retain_mb,
              min_free_mb=a.min_free_mb, families=_families(a.family), timeout=a.export_timeout, ops=ops,
              ops_exports={name: url.rstrip("/") for name, url in ops_exports})
    profiles = ProfileStore(config.MATCH_PROFILES_FILE)
    profiles.ensure()
    history_path = os.environ.get("SUREBET_ARB_HISTORY_DB") or os.path.join(a.history_dir, "arb_history.sqlite3")
    arb_history = ArbHistory(history_path, retain_days=a.retain_days,
                             retain_mb=a.retain_mb, min_free_mb=a.min_free_mb, defer_recovery=True, timeout=15.0)
    archive_writer = ArchiveWriter(arb_history, os.path.join(a.history_dir, "inspector-arb-pending.sqlite3"),
                                   timeout=15.0)
    review_db = a.review_db or os.path.join(a.history_dir, "review_queue.sqlite3")
    review_q = ReviewQueue(review_db, registry_path=config.MATCH_STORE_FILE)
    revalidator = ArbRevalidator(hub, review_queue=review_q)
    from .telegram_alerts import TelegramAlerter, _roi_jump_delta_env
    from .telegram_digest import TelegramDigestScheduler, read_bettracker_daily_status
    from .telegram_policy import DEFAULT_TELEGRAM_CONFIG, TelegramConfigStore
    from .telegram_routes import register_telegram_routes
    _tg_env_defaults = dict(DEFAULT_TELEGRAM_CONFIG)
    _tg_env_defaults["manual_review"] = (
        os.environ.get("TELEGRAM_MANUAL_REVIEW", "").strip().lower() not in ("0", "false", "no", "off")
    )
    _tg_env_defaults["roi_jump_delta_pct"] = min(50.0, max(0.0, float(_roi_jump_delta_env())))
    tg_config_store = TelegramConfigStore(
        os.path.join(a.history_dir, "telegram_config.json"),
        env_defaults=_tg_env_defaults,
    )
    _tg_bt_ref: list = [None]
    _tg_digest_ref: list = [None]

    def _tg_daily_limit_status():
        return read_bettracker_daily_status(_tg_bt_ref[0])

    def _tg_digest_status():
        dig = _tg_digest_ref[0]
        return dig.telemetry_snapshot() if dig is not None else None

    _tg = TelegramAlerter.from_env(
        clock=time.time,
        policy=revalidator.policy,
        config=tg_config_store.get(),
        daily_limit_provider=_tg_daily_limit_status,
        digest_status_fn=_tg_digest_status,
    )   # jediný env-pôvod; bez env disabled no-op
    arb = ArbSearch(hub, profiles=profiles, history=arb_history, archive_writer=archive_writer, overlap_producer=None,
                    revalidator=revalidator, review_queue=review_q, registry_path=config.MATCH_STORE_FILE,
                    telegram_alerter=_tg if _tg.enabled else None)
    journal_path = str(config.MATCH_STORE_FILE) + ".incorrect-match-journal.sqlite3"
    _startup_archive_replay(archive_writer, journal_path, arb._im_drain_pending)
    overlap_path = a.overlap_file or os.environ.get("SUREBET_OVERLAP_FILE") or os.path.join(a.history_dir, "overlap.json")
    overlap = OverlapProducer(output_path=overlap_path)
    arb.overlap_producer = overlap
    hub.processing_extra = arb.resource_summary
    proxies_path = a.proxies_file or os.environ.get(ENV_PROXIES_FILE) or os.path.join(a.history_dir, "proxies.json")
    proxy_store = ProxyConfigStore(proxies_path, probe_fn=inspector_probe)
    if os.environ.get("SUREBET_MONACOBET_STOP_FILE"):
        proxy_store.monaco_stop = Path(os.environ["SUREBET_MONACOBET_STOP_FILE"])
    outage_mon = OutageMonitor(hub, state_path=os.path.join(a.history_dir, "outage_incidents.json"))
    routes = RouteRegistry()
    register_overlap_route(routes, overlap)
    register_review_routes(routes, review_q, registry_path=config.MATCH_STORE_FILE)
    register_proxy_routes(routes, proxy_store)
    register_outage_routes(routes, outage_mon)
    if a.collection_socket:
        register_collection_routes(routes, a.collection_socket, hub.ops_view)
    log = logging.getLogger("surebet.inspector")
    try:
        bettracker, bettracker_enabled = _setup_bettracker(a, routes, operator_origin,
                                                           a.host, log, arb)
        pilot_ctx = _setup_pilot(a, routes, operator_origin, a.host, log, bettracker_enabled,
                                 bettracker=bettracker, arb=arb)
    except ValueError as e:
        ap.error(str(e))
    _tg_bt_ref[0] = bettracker
    tg_digest = TelegramDigestScheduler(
        sender=_tg,
        hub=hub,
        arb=arb,
        state_path=os.path.join(a.history_dir, "telegram_digest_state.json"),
        config=tg_config_store.get(),
        bettracker_reader=bettracker,
        backup_source=bettracker,
        backup_dir=a.bettracker_backups,
        clock=time.time,
    ) if _tg.enabled else None
    _tg_digest_ref[0] = tg_digest
    register_telegram_routes(
        routes,
        tg_config_store,
        alerter=_tg,
        digest=tg_digest,
        operator_origin=operator_origin,
    )
    resources = None
    if operator_origin:
        from .redesign.resources import ResourceDiagnostics
        resources = ResourceDiagnostics(a.host_status, quality_history=hub.quality_history,
                                        backups=a.bettracker_backups, profiles=os.getenv("SUREBET_PROFILES_DIR"))
    server = make_server(hub, arb, a.host, a.port, routes=routes, resources=resources,
                         operator_origin=operator_origin,
                         bettracker_enabled=bettracker_enabled)
    ingest = None
    if not a.no_ingest:
        pf = ProducersFile(a.producers)
        fleet = Fleet(hub, pf, state_path=os.path.join(a.history_dir, "servers.json"),
                      max_lanes=a.max_books, max_streams=a.max_streams)
        ingest = make_ingest_server(fleet, a.ingest_host, a.ingest_port, a.tls_cert, a.tls_key,
                                    int(a.max_body_mb * 1024 * 1024))
        threading.Thread(target=ingest.serve_forever, daemon=True, name="inspector-ingest").start()
    # `log` je už nastavený vyššie (setup BetTrackera).
    ops.start()
    hub.start()
    _rm_reporter = None
    if a.host_status:
        try:
            from ..ingestion import reader_memory as _rm

            def _rm_stores():
                return [ln.store for ln in hub.lanes()]

            _rm_path = _rm.default_output_path("inspector")
            if _rm_path is not None:
                _rm_reporter = _rm.Reporter(
                    _rm_stores, vector_caches_fn=lambda: _rm.inspector_vector_caches(hub),
                    path=_rm_path)
                _rm_reporter.start()
        except Exception:
            log.exception("reader-memory telemetria sa nespustila")
    if tg_digest is not None:
        tg_digest.start()
    log.info("Prevádzkový monitoring: ops %s; ops-file %s; host-status %s; export timeout %gs",
             [f"{n}={redact_url(u)}" for n, u in pairs] or "vypnutý",
             [f"{n}={p}" for n, p in file_pairs] or "vypnutý", a.host_status or "vypnutý", a.export_timeout)
    signal.signal(signal.SIGTERM, _interrupt)       # aj `kill` dopíše históriu (finally nižšie)
    log.info("Inšpektor kurzov: http://%s:%d  (zapnuté: %s; exporty: %s; história: %s)", a.host, server.server_address[1],
             ", ".join(enabled) or "žiadne", ", ".join(e.url for e in endpoints) or "žiadne", a.history_dir)
    st = profiles.state
    log.info("Profily párovania: %s (revízia %d; A %s v%d; porovnanie A/B %s, max. %.0f %% jadra)%s",
             config.MATCH_PROFILES_FILE, st["revision"], st["production"]["name"], st["production"]["version"],
             "zapnuté" if st["compare"]["enabled"] else "vypnuté", 100 * st["compare"]["max_cpu_share"],
             f" – CHYBA: {profiles.error}" if profiles.error else "")
    free = shutil.disk_usage(a.history_dir).free / 1024 ** 2
    log.info("História na stávkovku: %s alebo %s – platí, čo nastane skôr; rezerva disku %.0f MB, voľných %.0f MB",
             f"{a.retain_days:g} dní" if a.retain_days else "bez časového limitu",
             f"{a.retain_mb:g} MB" if a.retain_mb else "bez limitu veľkosti", a.min_free_mb, free)
    if a.retain_mb and free - a.min_free_mb < a.retain_mb:
        log.warning("Voľné miesto nad rezervou (%.0f MB) je menšie ako limit jednej stávkovky (%g MB): história sa "
                    "môže zastaviť na rezerve skôr, než ju obmedzí --retain-mb", free - a.min_free_mb, a.retain_mb)
    if ingest is not None:
        log.info("Príjem od serverov: %s://%s:%d/ingest/v1/batches (producenti: %s, %d)",
                 "https" if a.tls_cert else "http", a.ingest_host, ingest.server_address[1], a.producers,
                 len(fleet.producers.producers()))
    replay_stop = threading.Event()
    replay = threading.Thread(target=_archive_replay, args=(archive_writer, replay_stop, 3.0, journal_path, arb._im_drain_pending),
                              daemon=True, name="inspector-history-replay")
    replay.start()
    if resources:
        resources.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()            # najprv prestať prijímať príkazy (§13.1)
        if resources:
            resources.stop()
        if _rm_reporter is not None:
            try:
                _rm_reporter.stop()
            except Exception:
                pass
        if tg_digest is not None:
            try:
                tg_digest.stop(wait=True, timeout=5.0)
            except Exception as e:
                log.error("Telegram digest sa nezastavil čisto (%s)", type(e).__name__)
        if bettracker is not None:
            try:
                bettracker.close()       # dokončí transakcie, zastaví údržbu, uvoľní zámok
            except Exception as e:
                log.error("BetTracker sa nezatvoril čisto (%s)", type(e).__name__)
        if pilot_ctx is not None:
            try:
                pilot_ctx.close()
            except Exception as e:
                log.error("Pilot runtime sa nezatvoril čisto (%s)", type(e).__name__)
        if ingest is not None:
            ingest.shutdown()
            fleet.maintain()             # uloží známe servery na zobrazenie po reštarte
        stopped = arb.stop()
        if stopped:
            revalidator.close()
        _tg.close()
        if stopped:
            replay_stop.set()
            replay.join(timeout=5)
            if replay.is_alive():
                log.critical("Prehrávanie histórie ešte beží; čakám pred zatvorením databázy.")
                replay.join()
            if archive_writer.health()["ram_pending"]:
                log.critical("História nie je bezpečne uložená. Inspector čaká na obnovenie zápisu pred ukončením.")
                while archive_writer.health()["ram_pending"]:
                    archive_writer.flush()
                    if archive_writer.health()["ram_pending"]:
                        time.sleep(1)
            archive_writer.close()
            arb_history.close()
        else:
            log.error("arb worker beží ďalej — revalidator/história sa NEzatvárajú (fail-closed)")
        ops.stop()
        hub.close()                     # dopíše rozpracovanú históriu na disk
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
