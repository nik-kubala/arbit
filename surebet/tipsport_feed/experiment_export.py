"""Uloženie a zobrazenie PRE-MATCH a LIVE experimentu: sebestačné artefakty mimo repozitára.

Bez závislostí a bez siete. Súbory sa zapisujú do jedinečného temp adresára mimo repozitára
(``tempfile.mkdtemp``), atomicky (``.tmp`` + ``os.replace``) a po úspešnom behu ostávajú.

Uložený ``report.json`` je sebestačný: koreňové údaje výsledku (pre spotrebiteľov) dopĺňa
``export_schema`` a ``evidence.records`` s pôvodnými sanitizovanými prijatými správami, takže
report sa dá nezávisle prehrať cez ``capacity_report --experiment-json`` bez bežiaceho receivera.
"""
from __future__ import annotations

import html
import json
import os
import tempfile

from .capacity_report import render_experiment_report

__all__ = ["save_export", "render_report_html", "report_document", "ARTIFACT_NAMES",
           "EXPORT_SCHEMA"]

ARTIFACT_NAMES = {"markdown": "report.md", "json": "report.json", "record": "capture.jsonl",
                  "html": "report.html"}
EXPORT_SCHEMA = {"version": 1, "kind": "prematch-experiment-report", "evidence": "evidence.records"}
_AVAILABILITY_KEYS = ("initial_betting_enabled", "interval_initial_betting_enabled",
                      "predicted_betting_enabled", "final_betting_enabled")


def _atomic_write(path: str, data: bytes) -> None:
    """Zápis ``.tmp`` + ``os.replace``; pri zlyhaní sa cieľový súbor neprepíše."""
    tmp = f"{path}.tmp"
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def report_document(experiment_id: str, result: dict, record_rows: list[dict]) -> dict:
    """Koreňový JSON report: výsledok pre spotrebiteľov + schéma + pôvodné dôkazy.

    ``result`` sa nemení; kópia dostane ``export_schema`` a ``evidence.records`` s presne tými
    riadkami, ktoré vrátil ``MatchExperimentStore.export_record`` (žiadne odvodené agregáty).
    """
    document = dict(result)
    kind = "live-overview-experiment-report" if result.get("mode") == "live" else EXPORT_SCHEMA["kind"]
    if result.get("mechanism") == "lmjpid":
        kind = "live-lmjpid-experiment-report"
    document["export_schema"] = {**EXPORT_SCHEMA, "kind": kind, "experiment_id": experiment_id,
                                 "replay_command": "python -m surebet.tipsport_feed.capacity_report "
                                                   "--experiment-json report.json"}
    document["evidence"] = {"records": list(record_rows)}
    return document


def save_export(experiment_id: str, result: dict, record_rows: list[dict],
                directory: str | None = None) -> dict:
    """Zapíše štyri artefakty a vráti ich absolútne cesty (mimo repozitára).

    ``result`` je presne výsledok analyzátora (rovnaký ako ``GET /prematch/experiments/<id>``)
    vrátane natívnych tiel ``baseline.body`` a ``final.body``; ``record_rows`` sú pôvodné
    sanitizované prijaté riadky z ``export_record``. IO chyby sa propagujú; v takom prípade sa
    nič netvrdí ako uložené.
    """
    if directory is None:
        directory = tempfile.mkdtemp(prefix="surebet-experiment-")
    document = report_document(experiment_id, result, record_rows)
    payloads = {
        "markdown": render_experiment_report([result]).encode("utf-8"),
        "json": (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "record": "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in record_rows).encode("utf-8"),
        "html": render_report_html(experiment_id, result).encode("utf-8"),
    }
    files: dict[str, str] = {}
    for key, name in ARTIFACT_NAMES.items():
        path = os.path.abspath(os.path.join(directory, name))
        _atomic_write(path, payloads[key])
        files[key] = path
    return files


def _esc(value: object) -> str:
    return html.escape("–" if value is None else str(value))


def _display(value: object) -> str:
    return "–" if value is None else str(value)


def _availability(quote: dict) -> str:
    return "→".join(_display(quote.get(key)) for key in _AVAILABILITY_KEYS)


def _escaped_list(values: object) -> list[str]:
    return [_esc(value) for value in values] if isinstance(values, list) else []


def _lmjpid_report_html(experiment_id: str, result: dict) -> str:
    """Dve nezávislé LMJPID kontroly; názvy z natívnych dát sú vždy escapované."""
    parts = ["<!doctype html><html lang='sk'><head><meta charset='utf-8'>",
             "<meta name='viewport' content='width=device-width, initial-scale=1'>",
             "<title>Tipsport LIVE LMJPID</title>",
             "<style>body{font:15px system-ui;margin:2em;max-width:1100px}",
             "table{border-collapse:collapse;margin:1em 0}th,td{border:1px solid #ddd;padding:5px;text-align:left}",
             ".scroll{overflow-x:auto}code{overflow-wrap:anywhere}</style></head><body>",
             "<h1>LIVE LMJPID – detail a prehľad</h1>",
             f"<p>Experiment <code>{_esc(experiment_id)}</code>, zápas {_esc(result.get('match_id'))}.</p>",
             "<p>Každý interval má vlastný zdroj, kontrolu a výsledok. Pripojenie namespace "
             "nie je prijatá cena. JOIN_ROOM ODDS nie je predpoklad protokolu LMJPID. "
             "Žiadny výsledok nedokazuje úplnú kontinuitu ani odber všetkých zápasov.</p>",
             "<p>Dekóder prijíma natívny tvar <code>LM {patch, version}</code> overený prehratím "
             "proti kontrolnému REST (zistenie 47). Neznámy obsah ostáva v surových dôkazoch "
             "a nie je platnou predikciou. Lokálny mock sám nepreukazuje skutočný odber.</p>"]
    for name, label in (("detail_open", "Otvorený LIVE detail"),
                         ("overview_only", "Iba prehľad po fyzickom zatvorení detailu")):
        stage = (result.get("stages") or {}).get(name) or {}
        summary, protocol = stage.get("summary") or {}, stage.get("protocol") or {}
        continuity, subscription = stage.get("continuity") or {}, stage.get("subscription") or {}
        source, interval = stage.get("target_source") or {}, stage.get("interval") or {}
        parts += [f"<section><h2>{label}: {_esc(stage.get('outcome'))}</h2>",
                  f"<p>Zdroj: karta {_esc(source.get('tab_id'))}, generácia "
                  f"{_esc(source.get('generation'))}, <code>{_esc(source.get('path'))}</code>. "
                  f"Okno {_esc(interval.get('start_at', interval.get('closed_at')))} → "
                  f"{_esc(interval.get('end_at'))}; medzera ku kontrole "
                  f"{_esc(interval.get('control_gap_seconds'))} s.</p><ul>"]
        for title, key in (("Zmenené príležitosti", "changed_opps"), ("Pokryté zmeny", "covered_changes"),
                           ("Nepokryté zmeny", "uncovered_changes"), ("Nezhody", "mismatched_opps"),
                           ("Číselne zmenené detail-only", "detail_only_price_changed"),
                           ("Pokryté detail-only", "detail_only_covered"),
                           ("Nepokryté detail-only", "detail_only_missed"),
                           ("Zmeny dostupnosti", "availability_changed_opps"),
                           ("Zhoda všetkých stavov", "all_states_match"),
                           ("Prijaté LM", "lm_messages"), ("Aplikované LM", "applied_messages"),
                           ("Vylúčené z iného zdroja", "ignored_wrong_source")):
            parts.append(f"<li>{title}: {_esc(summary.get(key))}</li>")
        parts += ["</ul>", f"<p>Namespace <code>{_esc(subscription.get('namespace'))}</code>: "
                  f"žiadosť {_esc(subscription.get('namespace_requested'))}, potvrdenie "
                  f"{_esc(subscription.get('namespace_connected'))}, úplný zber "
                  f"{_esc(subscription.get('capture_complete'))}.</p>",
                  f"<p>Verzie: baseline {_esc(protocol.get('initial_version'))}, predikcia "
                  f"{_esc(protocol.get('predicted_version'))}, kontrola "
                  f"{_esc(protocol.get('control_version'))}; neznáme správy "
                  f"{_esc(protocol.get('unsupported_messages'))}. Udalosti "
                  f"{_esc(protocol.get('events'))}; obálky {_esc(protocol.get('schema_profiles'))}.</p>",
                  f"<p>Kontinuita: {_esc(continuity.get('status'))}, dokázaná: false.</p>"]
        diagnostics = []
        for key in ("missing_evidence", "reasons", "diagnostics"):
            diagnostics.extend(continuity.get(key) or [])
        diagnostics.extend(stage.get("limitations") or [])
        if protocol.get("gaps"):
            diagnostics.append(f"Medzery verzií: {protocol['gaps']}")
        if diagnostics:
            parts.append("<ul>" + "".join(f"<li>{_esc(item)}</li>" for item in diagnostics) + "</ul>")
        markets = stage.get("markets") or []
        if markets:
            parts.append("<h3>Všetky zachytené trhy</h3><div class='scroll'><table><tr>"
                         "<th>Tabuľka</th><th>Trh</th><th>Bunky</th><th>Zmenené</th>"
                         "<th>Pokryté</th><th>Nepokryté</th><th>Nezhody</th></tr>")
            for market in markets:
                parts.append("<tr>" + "".join(f"<td>{_esc(market.get(key))}</td>" for key in
                             ("table_id", "name", "cells", "changed", "covered", "uncovered", "mismatched"))
                             + "</tr>")
            parts.append("</table></div>")
        quotes = [q for q in stage.get("opportunities") or [] if q.get("changed") or q.get("matched") is False]
        if quotes:
            parts.append("<h3>Zmenené a nezhodné príležitosti</h3>"
                         "<p>Poradie dostupnosti a prítomnosti: baseline → začiatok okna → predikcia → kontrola.</p>"
                         "<div class='scroll'><table><tr><th>oppId</th><th>eventId</th><th>Trh</th>"
                         "<th>Bunka</th><th>Pôvodná</th><th>Začiatok okna</th><th>Predikcia</th>"
                         "<th>Kontrola</th><th>Detail-only</th><th>Pokryté zdrojom</th>"
                         "<th>Dostupnosť</th><th>Prítomnosť</th></tr>")
            for quote in quotes:
                values = [quote.get(key) for key in ("opp_id", "event_id", "table_name", "box_name",
                          "initial_odd", "interval_initial_odd", "predicted_odd", "final_odd",
                          "detail_only", "covered_by_source")]
                values += [_availability(quote), "→".join(_display(quote.get(key)) for key in
                           ("initial_present", "interval_initial_present", "predicted_present", "final_present"))]
                parts.append("<tr>" + "".join(f"<td>{_esc(value)}</td>" for value in values) + "</tr>")
            parts.append("</table></div>")
        parts.append("</section>")
    parts.append("<h2>Prenosné dôkazy</h2><p>Kontrolná medzera sama neurčuje čas straty odberu. "
                 "Zhodné ceny bez detail-only číselnej zmeny sú nejednoznačné.</p><ul>")
    for title, file in (("JSON s pôvodnými dôkazmi", "report.json"), ("Markdown", "report.md"),
                        ("Pôvodný záznam", "capture.jsonl")):
        parts.append(f"<li><a href='{file}'>{title}</a></li>")
    parts.append("</ul></body></html>")
    return "".join(parts)


def render_report_html(experiment_id: str, result: dict) -> str:
    """Statická bezpečná HTML stránka: escapovaný text, žiadne skripty ani Tipsport requesty.

    Odkazy na artefakty sú relatívne k samotnej stránke, takže stránka funguje aj po uložení
    na disk vedľa ``report.md``/``report.json``/``capture.jsonl``.
    """
    if result.get("mechanism") == "lmjpid":
        return _lmjpid_report_html(experiment_id, result)
    summary = result.get("summary") or {}
    interval = result.get("interval") or {}
    continuity = result.get("continuity") or {}
    subscription = result.get("subscription") or {}
    markets = result.get("markets") or []
    quotes = [quote for quote in (result.get("opportunities") or [])
              if quote.get("changed") or quote.get("covered_by_sport") or quote.get("matched") is False]
    is_live = result.get("mode") == "live"
    overview = result.get("overview_source" if is_live else "sport_source") or {}
    overview_label = "LIVE prehľad" if is_live else "PRE-MATCH šport"
    title = "Tipsport LIVE experiment" if is_live else "Tipsport PRE-MATCH experiment"
    parts = ["<!doctype html><html lang='sk'><head><meta charset='utf-8'>",
             "<meta name='viewport' content='width=device-width, initial-scale=1'>",
             f"<title>{title}</title>",
             "<style>body{font:15px system-ui;margin:2em;max-width:1000px}",
             "table{border-collapse:collapse;margin:1em 0}",
             "th,td{border:1px solid #ddd;padding:4px 8px;text-align:left}",
             "th{background:#f4f4f4}</style></head><body>",
             f"<h1>{title}</h1>",
             f"<p>Experiment <code>{_esc(experiment_id)}</code>, zápas "
             f"<strong>{_esc(result.get('match_id'))}</strong>, stav "
             f"<strong>{_esc(result.get('outcome'))}</strong>.</p>",
             f"<p>Viazaný {overview_label}: karta <code>{_esc(overview.get('tab_id') or '–')}</code>, "
             f"cesta <code>{_esc(overview.get('path') or '–')}</code>, generácia "
             f"<code>{_esc(overview.get('generation') or '–')}</code>.</p>",
             "<p>Meranie je pasívne: dokazuje iba pozorované správy, nikdy úplnú kontinuitu "
             "(<code>continuity.proven</code> je vždy <code>false</code>).</p>",
             "<h2>Zhrnutie</h2><ul>",
             f"<li>Kontinuita: {_esc(continuity.get('status'))}, dokázaná: {_esc(continuity.get('proven'))}</li>",
             f"<li>Okno: zavretie {_esc(interval.get('closed_at'))} → koniec {_esc(interval.get('end_at'))} "
             f"({_esc(interval.get('seconds'))} s)</li>",
             f"<li>Zmeny cien alebo dostupnosti: zmenené {_esc(summary.get('changed_opps'))}, "
             f"pokryté {_esc(summary.get('covered_changes'))}, "
             f"nepokryté {_esc(summary.get('uncovered_changes'))}</li>",
             f"<li>Zmeny dostupnosti: {_esc(summary.get('availability_changed_opps'))} príležitostí; "
             f"číselné zmeny detail-only: {_esc(summary.get('detail_only_price_changed'))}, "
             f"nepokryté detail-only: {_esc(summary.get('detail_only_missed'))}</li>",
             f"<li>Detail-only príležitosti: {_esc(summary.get('detail_only_opps'))}</li>",
             "</ul>"]
    if is_live:
        parts.append("<p>Pozorované websocketové LM (iba diagnostika, nie vstup predikcie): "
                     f"{_esc(summary.get('observed_lm_messages', '–'))}.</p>")
    observed_reasons = _escaped_list(continuity.get("reasons"))
    if observed_reasons:
        parts.append("<p>Pozorované dôvody stavu kontinuity:</p><ul>"
                     + "".join(f"<li>{item}</li>" for item in observed_reasons) + "</ul>")
    missing = _escaped_list(continuity.get("missing_evidence"))
    if missing:
        parts.append("<p>Chýbajúce dôkazy kontinuity: <code>" + "</code>, <code>".join(missing) + "</code></p>")
    diagnostics = _escaped_list(continuity.get("diagnostics"))
    if diagnostics:
        parts.append("<ul>" + "".join(f"<li>{item}</li>" for item in diagnostics) + "</ul>")
    parts.append("<h2>Odber a pripojenie</h2>")
    if subscription:
        parts.append("<ul>"
             f"<li>Namespace: <code>{_esc(subscription.get('namespace'))}</code>, stav: "
             f"<strong>{_esc(subscription.get('status'))}</strong>, namespace pripojený: "
             f"{_esc(_display(subscription.get('namespace_connected')))}, JOIN_ROOM ODDS požiadaný: "
             f"{_esc(_display(subscription.get('join_room_odds_requested')))}, prijaté UO: "
             f"{_esc(subscription.get('observed_uo_messages'))}, zber úplný: "
             f"{_esc(_display(subscription.get('capture_complete')))}, aktivita v okne: "
             f"{_esc(_display(subscription.get('window_activity')))}</li>"
             "</ul>")
        sockets = subscription.get("sockets") or []
        if sockets:
            parts.append("<table><tr><th>Socket</th><th>Otvorený</th><th>Handshake</th>"
                         "<th>Pripojenie MID</th><th>JOIN ODDS</th><th>Posledná aktivita</th>"
                         "<th>Aktívny</th><th>Pripojený</th><th>ODDS požiadaný</th></tr>")
            for socket in sockets:
                parts.append("<tr>" + "".join(f"<td>{_esc(_display(value))}</td>" for value in (
                    socket.get("socket_id"), socket.get("opened_at"), socket.get("handshake_at"),
                    socket.get("namespace_connect_at"), socket.get("join_room_odds_at"),
                    socket.get("last_activity_at"), socket.get("active"), socket.get("namespace_connected"),
                    socket.get("join_room_odds_requested"))) + "</tr>")
            parts.append("</table>")
        else:
            parts.append("<p>Žiadne zachytené soketové metadáta.</p>")
        missing_subscription = _escaped_list(subscription.get("missing_evidence"))
        if missing_subscription:
            parts.append("<p>Chýbajúce dôkazy odberu: <code>"
                         + "</code>, <code>".join(missing_subscription) + "</code></p>")
        reasons = _escaped_list(subscription.get("reasons"))
        if reasons:
            parts.append("<ul>" + "".join(f"<li>{item}</li>" for item in reasons) + "</ul>")
    else:
        parts.append("<p>Analyzátor neposkytol údaje o odbere.</p>")
    parts.append("<h2>Trhy</h2>")
    if markets:
        parts.append("<table><tr><th>Tabuľka</th><th>Trh</th><th>Bunky</th><th>Zmenené</th>"
                     "<th>Pokryté</th><th>Nepokryté</th></tr>")
        for market in markets:
            parts.append("<tr>" + "".join(
                f"<td>{_esc(value)}</td>" for value in (market.get("table_id"), market.get("name"),
                                                        market.get("cells"), market.get("changed"),
                                                        market.get("covered"), market.get("uncovered"))
            ) + "</tr>")
        parts.append("</table>")
    else:
        parts.append("<p>Žiadne porovnateľné trhy.</p>")
    parts.append("<h2>Zmeny a nesúlady cien</h2>")
    if quotes:
        parts.append("<table><tr><th>oppId</th><th>eventId</th><th>Názov</th><th>Trh</th><th>Podmienka</th>"
                     "<th>Pôvodná</th><th>Začiatok okna</th><th>Predikcia</th><th>Kontrola</th>"
                     "<th>Pokryté prehľadom</th><th>Dostupnosť</th><th>Výsledok</th><th>Poznámka</th></tr>")
        for quote in quotes:
            parts.append("<tr>" + "".join(
                f"<td>{_esc(value)}</td>" for value in (quote.get("opp_id"), quote.get("event_id"), quote.get("name"),
                                                        quote.get("table_name"), quote.get("box_name"),
                                                        quote.get("initial_odd"), quote.get("interval_initial_odd"),
                                                        quote.get("predicted_odd"), quote.get("final_odd"),
                                                        quote.get("covered_by_sport"), _availability(quote),
                                                        quote.get("outcome"), quote.get("reason"))
            ) + "</tr>")
        parts.append("</table>")
    else:
        parts.append("<p>Žiadne pozorované zmeny cien.</p>")
    limitations = result.get("limitations") or []
    if limitations:
        parts.append("<h2>Obmedzenia</h2><ul>")
        parts.extend(f"<li>{_esc(item)}</li>" for item in limitations)
        parts.append("</ul>")
    parts.append("<h2>Uložené artefakty</h2><ul>")
    for label, name in (("Markdown report", "report.md"), ("JSON report (s dôkazmi)", "report.json"),
                        ("Záznam (JSONL)", "capture.jsonl")):
        parts.append(f"<li><a href='{_esc(name)}'>{label}</a></li>")
    parts.append("</ul></body></html>")
    return "".join(parts)
