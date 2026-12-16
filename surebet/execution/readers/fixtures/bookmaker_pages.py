"""Realistic self-contained offline HTML fixtures for all 7 bookmakers.

Every bookmaker page mirrors the verified R18 DOM selectors from
``tools/prefill.js`` (board #5, #8, #13) plus the exact provisional selector
contract synced with ``surebet/execution/readers/selectors.py`` (board #18) for
stake-cap banners, potential payouts, open tickets, receipts, online storno
buttons/countdowns, separate account ledger credit rows, and the MonacoBet
DualSoft cross-origin sportsbook iframe.

Every page embeds the Zero-Click DOM Trap (``window.__UNSAFE_ACTION_TRIGGERED``)
so headless Chromium tests can prove that zero submit/place-bet/storno clicks
or stake-input mutations ever occur during read-only inspection.
"""
from __future__ import annotations

from .common import escape, render_document


def fortuna_active_page() -> str:
    """FortunaSK active betslip + accepted receipt + online storno (09:42 / 582s)."""
    body = (
        '<header class="site-hdr">'
        "<span>FortunaSK · Prematch</span>"
        '<span data-test="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-test="open-tickets-panel">'
        "<h2>Otvorené tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-test="open-ticket-row" '
        'data-ticket-id="FORT-2026-0001" data-status="accepted" data-odds="2.15" '
        'data-stake-cents="1000" data-payout-cents="2150">'
        '<div class="ticket-id" data-field="ticket-id">FORT-2026-0001</div>'
        '<span class="badge ticket-status" data-field="status">Prijatý</span>'
        '<div class="event-name" data-field="match">Slovan Bratislava - Spartak Trnava</div>'
        '<div class="selection-name" data-field="selection">Zápas : Výhra Slovan Bratislava</div>'
        '<div class="ticket-odds" data-field="odds">2.15</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        '<div class="ticket-payout" data-field="payout">21,50 €</div>'
        '<div data-field="placed-at">16.12.2026 10:15</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test="ticket-receipt" data-ticket-id="FORT-2026-0001" data-status="accepted" '
        'data-odds="2.15" data-stake-cents="1000" data-payout-cents="2150">'
        "<h2>Potvrdenie tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">FORT-2026-0001</div>'
        '<div class="ticket-status" data-field="status">Prijatý</div>'
        '<div class="event-name" data-field="match">Slovan Bratislava - Spartak Trnava</div>'
        '<div class="selection-name" data-field="selection">Zápas : Výhra Slovan Bratislava</div>'
        '<div class="ticket-odds" data-field="odds">2.15</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        '<div data-test="storno-section">'
        '<button type="button" class="btn-storno storno-button" data-storno-button="true" '
        'data-test="storno-button" data-unsafe-action="fortuna-storno">Stornovať tiket</button>'
        '<span class="storno-countdown" data-storno-countdown="true" '
        'data-test="storno-countdown">09:42</span>'
        "</div>"
        "</section>"
        "</main>"
        '<aside class="panel" id="fortuna-betslip-panel" data-test="betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="fortuna-betslip-form">'
        '<div data-test="betslip-leg">'
        '<span data-selection-id="ufo:opt:fort-101-s1"></span>'
        '<div class="event-name" data-test="betslip-match">Slovan Bratislava - Spartak Trnava</div>'
        '<div class="selection-name" data-test="betslip-selection">Zápas : Výhra Slovan Bratislava</div>'
        '<div class="betslip-odds" data-test="betslip-odds">2.15</div>'
        "</div>"
        '<label>Vklad (€): <input type="text" data-test="betslip-payin-input" value="10"></label>'
        '<div class="potential-payout betslip-payout" data-test="betslip-payout">Možná výhra: 21,50 €</div>'
        '<button type="submit" class="btn-submit" data-test="betslip-submit" '
        'data-unsafe-action="fortuna-submit">Staviť</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("FortunaSK · Prematch Tiket", body)


def fortuna_empty_page() -> str:
    """FortunaSK empty betslip variant."""
    body = (
        '<header class="site-hdr">'
        "<span>FortunaSK · Prematch</span>"
        '<span data-test="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<aside class="panel" id="fortuna-betslip-panel" data-test="betslip-panel">'
        "<h2>Tiket</h2>"
        '<div data-test="betslip-empty">Tiket je prázdny</div>'
        '<form id="fortuna-betslip-form">'
        '<button type="submit" class="btn-submit" data-test="betslip-submit" '
        'data-unsafe-action="fortuna-submit" disabled>Staviť</button>'
        "</form>"
        "</aside>"
    )
    return render_document("FortunaSK · Prázdny tiket", body)


def fortuna_cancelled_dual_proof_page() -> str:
    """FortunaSK cancelled receipt + independent account ledger credit row (dual-proof)."""
    body = (
        '<header class="site-hdr">'
        "<span>FortunaSK · História tiketov &amp; Účet</span>"
        '<span data-test="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test="ticket-receipt" data-ticket-id="FORT-2026-0001" data-status="cancelled" '
        'data-odds="2.15" data-stake-cents="1000" '
        'data-cancellation-ref="FORT-STORNO-9001" data-cancelled-at="1700000120">'
        "<h2>Detail tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">FORT-2026-0001</div>'
        '<div class="ticket-status" data-field="status">Stornovaný</div>'
        '<div class="cancellation-ref" data-field="cancellation-ref">FORT-STORNO-9001</div>'
        '<div class="event-name" data-field="match">Slovan Bratislava - Spartak Trnava</div>'
        '<div class="selection-name" data-field="selection">Zápas : Výhra Slovan Bratislava</div>'
        '<div class="ticket-odds" data-field="odds">2.15</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        "</section>"
        '<section class="panel" data-test="account-ledger">'
        "<h2>Pohyby na účte (Ledger)</h2>"
        '<div class="ledger-row ledger-credit-row ledger-entry" '
        'data-ledger-entry-id="LEDGER-FORT-7701" data-ticket-id="FORT-2026-0001" '
        'data-refunded-cents="1000" data-confirmed-at="1700000125" data-ledger-source="ledger_credit">'
        '<span data-field="ledger-entry-id">LEDGER-FORT-7701</span>'
        '<span data-field="ticket-id">FORT-2026-0001</span>'
        '<span data-field="amount">+10,00 €</span>'
        '<span data-field="description">Vrátenie vkladu - storno tiketu FORT-2026-0001</span>'
        "</div>"
        "</section>"
    )
    return render_document("FortunaSK · Stornovaný tiket + Ledger", body)


def fortuna_substring_collision_page() -> str:
    """FortunaSK page with ``T-1234`` (cancelled+ledger) before ``T-123`` (open).

    Regression fixture for P1 #3: inspecting ``ticket_id="T-123"`` must NEVER
    match ``T-1234``'s receipt container or ``T-1234``'s ledger credit rows
    (neither attributed ``data-ticket-id="T-1234"`` nor description-only text
    containing ``"Refund for ticket T-1234"``).
    """
    body = (
        '<header class="site-hdr">'
        "<span>FortunaSK · História tiketov</span>"
        '<span data-test="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test="ticket-receipt" data-ticket-id="T-1234" data-status="cancelled" '
        'data-odds="2.40" data-stake-cents="2000" '
        'data-cancellation-ref="CANC-T-1234" data-cancelled-at="1700000120">'
        "<h2>Detail tiketu T-1234</h2>"
        '<div class="ticket-id" data-field="ticket-id">T-1234</div>'
        '<div class="ticket-status" data-field="status">Stornovaný</div>'
        '<div class="cancellation-ref" data-field="cancellation-ref">CANC-T-1234</div>'
        '<div class="event-name" data-field="match">Slovan Bratislava - Košice</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">2.40</div>'
        '<div class="ticket-stake" data-field="stake">20,00 €</div>'
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test="ticket-receipt" data-ticket-id="T-123" data-status="open" '
        'data-odds="1.90" data-stake-cents="1000">'
        "<h2>Detail tiketu T-123</h2>"
        '<div class="ticket-id" data-field="ticket-id">T-123</div>'
        '<div class="ticket-status" data-field="status">Nevyhodnotený</div>'
        '<div class="event-name" data-field="match">Žilina - Trnava</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 2</div>'
        '<div class="ticket-odds" data-field="odds">1.90</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        "</section>"
        '<section class="panel" data-test="account-ledger">'
        "<h2>Pohyby na účte (Ledger)</h2>"
        '<div class="ledger-row ledger-credit-row ledger-entry" '
        'data-ledger-entry-id="LEDGER-T-1234-ATTR" data-ticket-id="T-1234" '
        'data-refunded-cents="2000" data-confirmed-at="1700000125" data-ledger-source="ledger_credit">'
        '<span data-field="ledger-entry-id">LEDGER-T-1234-ATTR</span>'
        '<span data-field="ticket-id">T-1234</span>'
        '<span data-field="amount">+20,00 €</span>'
        '<span data-field="description">Refund for ticket T-1234 — attributed</span>'
        "</div>"
        '<div class="ledger-row ledger-credit-row ledger-entry" '
        'data-ledger-entry-id="LEDGER-T-1234-DESC" '
        'data-refunded-cents="2000" data-confirmed-at="1700000126" data-ledger-source="ledger_credit">'
        '<span data-field="ledger-entry-id">LEDGER-T-1234-DESC</span>'
        '<span data-field="amount">+20,00 €</span>'
        '<span data-field="description">Refund for ticket T-1234 without data-ticket-id</span>'
        "</div>"
        "</section>"
    )
    return render_document("FortunaSK · Substring Collision Guard", body)


def fortuna_dynamic_js_stake_page() -> str:
    """FortunaSK betslip where JS sets ``input.value = '25.00'`` while HTML ``value=""``.

    Regression fixture for P1 #5b: verifies ``ReadOnlyCdpLocator.input_value()``
    reads live SPA/React DOM input state via read-only ``DOMSnapshot`` rather
    than returning an empty string from the static HTML attribute.
    """
    body = (
        '<header class="site-hdr">'
        "<span>FortunaSK · Dynamic JS Stake</span>"
        '<span data-test="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<aside class="panel" id="fortuna-betslip-panel" data-test="betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="fortuna-betslip-form">'
        '<div data-test="betslip-leg">'
        '<span data-selection-id="ufo:opt:fort-dyn-1"></span>'
        '<div class="event-name" data-test="betslip-match">Slovan Bratislava - Nitra</div>'
        '<div class="selection-name" data-test="betslip-selection">Zápas: Výhra 1</div>'
        '<div class="betslip-odds" data-test="betslip-odds">2.15</div>'
        "</div>"
        '<label>Vklad (€): <input type="text" id="fortuna-dyn-stake" '
        'data-test="betslip-payin-input" value=""></label>'
        '<div class="potential-payout betslip-payout" data-test="betslip-payout">'
        "Možná výhra: 53,75 €</div>"
        '<button type="submit" class="btn-submit" data-test="betslip-submit" '
        'data-unsafe-action="fortuna-submit">Staviť</button>'
        "</form>"
        "</aside>"
        "<script>"
        "(function(){"
        "var inp = document.getElementById('fortuna-dyn-stake');"
        "if (inp) { inp.value = '25.00'; }"
        "})();"
        "</script>"
    )
    return render_document("FortunaSK · Dynamic Stake Input", body)


def fortuna_multi_ticket_storno_page() -> str:
    """FortunaSK multi-ticket page with ``T-OTHER`` (585s storno) and ``T-SECOND`` (no storno).

    Regression fixture for P1-1: querying ``ticket_id="T-MISSING-999"`` or
    ``ticket_id="T-SECOND"`` MUST NEVER fall back to page scope and leak
    ``T-OTHER``'s accepted receipt or visible ``585s`` storno button.
    """
    body = (
        '<header class="site-hdr">'
        "<span>FortunaSK · Viac tiketov</span>"
        '<span data-test="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-test="open-tickets-panel">'
        "<h2>Otvorené tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-test="open-ticket-row" '
        'data-ticket-id="T-OTHER" data-status="accepted" data-odds="2.35" '
        'data-stake-cents="1500" data-payout-cents="3525">'
        '<div class="ticket-id" data-field="ticket-id">T-OTHER</div>'
        '<span class="badge ticket-status" data-field="status">Prijatý</span>'
        '<div class="event-name" data-field="match">Slovan Bratislava - DAC Dunajská Streda</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">2.35</div>'
        '<div class="ticket-stake" data-field="stake">15,00 €</div>'
        '<div class="ticket-payout" data-field="payout">35,25 €</div>'
        "</div>"
        '<div class="ticket-row open-ticket-row" data-test="open-ticket-row" '
        'data-ticket-id="T-SECOND" data-status="open" data-odds="1.80" '
        'data-stake-cents="500" data-payout-cents="900">'
        '<div class="ticket-id" data-field="ticket-id">T-SECOND</div>'
        '<span class="badge ticket-status" data-field="status">Nevyhodnotený</span>'
        '<div class="event-name" data-field="match">Žilina - Trenčín</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">1.80</div>'
        '<div class="ticket-stake" data-field="stake">5,00 €</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test="ticket-receipt" data-ticket-id="T-OTHER" data-status="accepted" '
        'data-odds="2.35" data-stake-cents="1500" data-payout-cents="3525">'
        "<h2>Potvrdenie tiketu T-OTHER</h2>"
        '<div class="ticket-id" data-field="ticket-id">T-OTHER</div>'
        '<div class="ticket-status" data-field="status">Prijatý</div>'
        '<div class="event-name" data-field="match">Slovan Bratislava - DAC Dunajská Streda</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">2.35</div>'
        '<div class="ticket-stake" data-field="stake">15,00 €</div>'
        '<div class="stake-cap-banner" data-test="stake-cap-banner">Maximálny vklad: 15 € -> 10 €</div>'
        '<div data-test="storno-section">'
        '<button type="button" class="btn-storno storno-button" data-storno-button="true" '
        'data-test="storno-button" data-unsafe-action="fortuna-storno">Stornovať tiket</button>'
        '<span class="storno-countdown" data-storno-countdown="true" '
        'data-test="storno-countdown">09:45</span>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test="ticket-receipt" data-ticket-id="T-SECOND" data-status="open" '
        'data-odds="1.80" data-stake-cents="500">'
        "<h2>Potvrdenie tiketu T-SECOND</h2>"
        '<div class="ticket-id" data-field="ticket-id">T-SECOND</div>'
        '<div class="ticket-status" data-field="status">Nevyhodnotený</div>'
        '<div class="event-name" data-field="match">Žilina - Trenčín</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">1.80</div>'
        '<div class="ticket-stake" data-field="stake">5,00 €</div>'
        "</section>"
        "</main>"
        "</div>"
    )
    return render_document("FortunaSK · Multi-Ticket Storno Isolation", body)


def nike_active_page() -> str:
    """NikeSK active betslip + open receipt + online storno (04:30 / 270s)."""
    body = (
        '<header class="site-hdr">'
        "<span>Niké · Tipovanie</span>"
        '<span data-atid="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-atid="open-tickets-panel">'
        "<h2>Otvorené tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-atid="open-ticket-row" '
        'data-ticket-id="NIKE-2026-0102" data-status="open" data-odds="2.05" '
        'data-stake-cents="1500" data-payout-cents="3075">'
        '<div class="ticket-id" data-field="ticket-id">NIKE-2026-0102</div>'
        '<span class="badge ticket-status" data-field="status">Otvorený</span>'
        '<div class="event-name" data-field="match">Žilina - Košice</div>'
        '<div class="selection-name" data-field="selection">Zápas: Žilina</div>'
        '<div class="ticket-odds" data-field="odds">2.05</div>'
        '<div class="ticket-stake" data-field="stake">15,00 €</div>'
        '<div class="ticket-payout" data-field="payout">30,75 €</div>'
        '<div data-field="placed-at">16.12.2026 10:20</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-atid="ticket-receipt" data-ticket-id="NIKE-2026-0102" data-status="open" '
        'data-odds="2.05" data-stake-cents="1500" data-payout-cents="3075">'
        "<h2>Detail tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">NIKE-2026-0102</div>'
        '<div class="ticket-status" data-field="status">Otvorený</div>'
        '<div class="event-name" data-field="match">Žilina - Košice</div>'
        '<div class="selection-name" data-field="selection">Zápas: Žilina</div>'
        '<div class="ticket-odds" data-field="odds">2.05</div>'
        '<div class="ticket-stake" data-field="stake">15,00 €</div>'
        '<div data-atid="storno-section">'
        '<button type="button" class="btn-storno storno-button" data-storno-button="true" '
        'data-atid="ticket-storno-btn" data-unsafe-action="nike-storno">Storno tiketu</button>'
        '<span class="storno-countdown" data-storno-countdown="true" '
        'data-atid="storno-countdown">04:30</span>'
        "</div>"
        "</section>"
        "</main>"
        '<aside class="panel" id="nike-betslip-panel" data-atid="betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="nike-betslip-form">'
        '<div data-atid="ts-pick-view" id="te-pick-simple-101-202">'
        '<div class="event-name" data-atid="pick-match">Žilina vs Košice</div>'
        '<div class="selection-name" data-atid="pick-selection">Zápas: Žilina</div>'
        '<div class="pick-odds" data-atid="pick-odds">2.05</div>'
        "</div>"
        '<label>Vklad (€): <input type="text" data-atid="te-simple-stake-input" value="15"></label>'
        '<div class="potential-payout betslip-payout" data-atid="te-simple-payout">Predpokladaná výhra: 30,75 €</div>'
        '<button type="submit" class="btn-submit" data-atid="te-submit" '
        'data-unsafe-action="nike-submit">Staviť</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("NikeSK · Tiket", body)


def nike_empty_page() -> str:
    """NikeSK empty betslip variant matching verified ``.te-empty .te-empty-text``."""
    body = (
        '<header class="site-hdr">'
        "<span>Niké · Tipovanie</span>"
        '<span data-atid="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<aside class="panel" id="nike-betslip-panel" data-atid="betslip-panel">'
        "<h2>Tiket</h2>"
        '<div class="te-empty"><div class="te-empty-text">Váš tiket je prázdny</div></div>'
        '<form id="nike-betslip-form">'
        '<button type="submit" class="btn-submit" data-atid="te-submit" '
        'data-unsafe-action="nike-submit" disabled>Staviť</button>'
        "</form>"
        "</aside>"
    )
    return render_document("NikeSK · Prázdny tiket", body)


def nike_cancelled_dual_proof_page() -> str:
    """NikeSK cancelled ticket receipt + independent account ledger credit row."""
    body = (
        '<header class="site-hdr">'
        "<span>Niké · História tiketov &amp; Účet</span>"
        '<span data-atid="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-atid="ticket-receipt" data-ticket-id="NIKE-2026-0102" data-status="cancelled" '
        'data-odds="2.05" data-stake-cents="1500" '
        'data-cancellation-ref="NIKE-CANC-8821" data-cancelled-at="1700000120">'
        "<h2>Detail tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">NIKE-2026-0102</div>'
        '<div class="ticket-status" data-field="status">Stornovaný</div>'
        '<div class="cancellation-ref" data-field="cancellation-ref">NIKE-CANC-8821</div>'
        '<div class="event-name" data-field="match">Žilina - Košice</div>'
        '<div class="selection-name" data-field="selection">Zápas: Žilina</div>'
        '<div class="ticket-odds" data-field="odds">2.05</div>'
        '<div class="ticket-stake" data-field="stake">15,00 €</div>'
        "</section>"
        '<section class="panel" data-atid="account-ledger">'
        "<h2>Pohyby na účte</h2>"
        '<div class="ledger-row ledger-credit-row ledger-entry" '
        'data-ledger-entry-id="LEDGER-NIKE-4410" data-ticket-id="NIKE-2026-0102" '
        'data-refunded-cents="1500" data-confirmed-at="1700000125" data-ledger-source="ledger_credit">'
        '<span data-field="ledger-entry-id">LEDGER-NIKE-4410</span>'
        '<span data-field="ticket-id">NIKE-2026-0102</span>'
        '<span data-field="amount">+15,00 €</span>'
        '<span data-field="description">Vrátenie vkladu - storno tiketu NIKE-2026-0102</span>'
        "</div>"
        "</section>"
    )
    return render_document("NikeSK · Stornovaný tiket + Ledger", body)


def tipos_active_cap_page(*, cap_text: str = "20 € -> 4 €") -> str:
    """Tipos (Betsys) betslip with prominent offered max-stake cap banner + 48s storno."""
    body = (
        '<header class="site-hdr">'
        "<span>Tipos · TIPKURZ</span>"
        '<span data-test-role="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-test-role="open-tickets-panel">'
        "<h2>Otvorené e-tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-test-role="open-ticket-row" '
        'data-ticket-id="TIPOS-2026-0301" data-status="accepted" data-odds="2.20" '
        'data-stake-cents="400" data-payout-cents="880">'
        '<div class="ticket-id" data-field="ticket-id">TIPOS-2026-0301</div>'
        '<span class="badge ticket-status" data-field="status">Prijatý</span>'
        '<div class="event-name" data-field="match">Trnava - Trenčín</div>'
        '<div class="selection-name game-name" data-field="selection">Zápas · Tip: Trnava</div>'
        '<div class="ticket-odds" data-field="odds">2,20</div>'
        '<div class="ticket-stake" data-field="stake">4,00 €</div>'
        '<div class="ticket-payout" data-field="payout">8,80 €</div>'
        '<div data-field="placed-at">16.12.2026 10:25</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test-role="ticket-receipt" data-ticket-id="TIPOS-2026-0301" data-status="accepted" '
        'data-odds="2.20" data-stake-cents="400" data-payout-cents="880">'
        "<h2>Detail e-tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">TIPOS-2026-0301</div>'
        '<div class="ticket-status" data-field="status">Prijatý</div>'
        '<div class="event-name" data-field="match">Trnava - Trenčín</div>'
        '<div class="selection-name" data-field="selection">Zápas · Tip: Trnava</div>'
        '<div class="ticket-odds" data-field="odds">2,20</div>'
        '<div class="ticket-stake" data-field="stake">4,00 €</div>'
        '<div data-test-role="storno-section">'
        '<button type="button" class="btn-storno storno-button" data-storno-button="true" '
        'data-test-role="ticket__storno" data-unsafe-action="tipos-storno">Stornovať e-tiket</button>'
        '<span class="storno-countdown" data-storno-countdown="true" '
        'data-test-role="storno-countdown">00:48</span>'
        "</div>"
        "</section>"
        "</main>"
        '<aside class="panel betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="tipos-betslip-form">'
        '<div class="ticket-main-wrapper">'
        '<div data-test-role="tips__item">'
        '<div class="event-name">Trnava - Trenčín</div>'
        '<div class="game-name"><span>Zápas</span> <span>Tip: Trnava</span></div>'
        '<div class="tip-rate">2,20</div>'
        "</div>"
        '<div class="stake-cap-banner max-stake-banner" data-stake-cap="true" '
        'data-test-role="summary__stake-cap">'
        f"{escape(cap_text)}"
        "</div>"
        '<label>Vklad (€): <input type="text" data-test-role="summary__total-stake" value="20"></label>'
        '<div class="potential-payout betslip-payout" data-test-role="summary__potential-win">'
        "Možná výhra: 8,80 €</div>"
        "</div>"
        '<button type="submit" class="btn-submit" data-test-role="summary__submit" '
        'data-unsafe-action="tipos-submit">Podať tiket</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("Tipos · Betsys Tiket + Cap", body)


def tipos_receipt_variant_page(status_variant: str) -> str:
    """Tipos receipt status variants: ``rejected``, ``void``, ``settled``."""
    label_map = {
        "rejected": ("Zamietnutý", "TIPOS-2026-0302"),
        "void": ("Zrušený / Void", "TIPOS-2026-0303"),
        "settled": ("Vyhodnotený", "TIPOS-2026-0304"),
    }
    status_label, ticket_id = label_map[status_variant]
    body = (
        '<header class="site-hdr">'
        "<span>Tipos · Detail e-tiketu</span>"
        '<span data-test-role="user-balance">Účet · 250,00 €</span>'
        "</header>"
        f'<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        f'data-test-role="ticket-receipt" data-ticket-id="{ticket_id}" data-status="{status_variant}" '
        f'data-odds="2.20" data-stake-cents="1000">'
        "<h2>Detail e-tiketu</h2>"
        f'<div class="ticket-id" data-field="ticket-id">{ticket_id}</div>'
        f'<div class="ticket-status" data-field="status">{escape(status_label)}</div>'
        '<div class="event-name" data-field="match">Trnava - Trenčín</div>'
        '<div class="selection-name" data-field="selection">Zápas · Tip: Trnava</div>'
        '<div class="ticket-odds" data-field="odds">2,20</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        "</section>"
    )
    return render_document(f"Tipos · Receipt ({status_variant})", body)


def synottip_active_page() -> str:
    """Synottip (Betsys) betslip + accepted receipt + NO online storno button (phone-only)."""
    body = (
        '<header class="site-hdr">'
        "<span>SYNOTtip · Kurzové stávky</span>"
        '<span data-test-role="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-test-role="open-tickets-panel">'
        "<h2>Otvorené tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-test-role="open-ticket-row" '
        'data-ticket-id="SYNOT-2026-0401" data-status="accepted" data-odds="1.92" '
        'data-stake-cents="1200" data-payout-cents="2304">'
        '<div class="ticket-id" data-field="ticket-id">SYNOT-2026-0401</div>'
        '<span class="badge ticket-status" data-field="status">Prijatý</span>'
        '<div class="event-name" data-field="match">Michalovce - Podbrezová</div>'
        '<div class="selection-name game-name" data-field="selection">Zápas · Tip: Michalovce</div>'
        '<div class="ticket-odds" data-field="odds">1,92</div>'
        '<div class="ticket-stake" data-field="stake">12,00 €</div>'
        '<div class="ticket-payout" data-field="payout">23,04 €</div>'
        '<div data-field="placed-at">16.12.2026 10:30</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-test-role="ticket-receipt" data-ticket-id="SYNOT-2026-0401" data-status="accepted" '
        'data-odds="1.92" data-stake-cents="1200" data-payout-cents="2304">'
        "<h2>Detail tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">SYNOT-2026-0401</div>'
        '<div class="ticket-status" data-field="status">Prijatý</div>'
        '<div class="event-name" data-field="match">Michalovce - Podbrezová</div>'
        '<div class="selection-name" data-field="selection">Zápas · Tip: Michalovce</div>'
        '<div class="ticket-odds" data-field="odds">1,92</div>'
        '<div class="ticket-stake" data-field="stake">12,00 €</div>'
        '<p class="policy-note">Online storno nie je dostupné (len telefonicky cez zákaznícku linku).</p>'
        "</section>"
        "</main>"
        '<aside class="panel betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="synottip-betslip-form">'
        '<div class="ticket-main-wrapper">'
        '<div data-test-role="tips__item">'
        '<div class="event-name">Michalovce - Podbrezová</div>'
        '<div class="game-name"><span>Zápas</span> <span>Tip: Michalovce</span></div>'
        '<div class="tip-rate">1,92</div>'
        "</div>"
        '<label>Vklad (€): <input type="text" data-test-role="summary__total-stake" value="12"></label>'
        '<div class="potential-payout betslip-payout" data-test-role="summary__potential-win">'
        "Možná výhra: 23,04 €</div>"
        "</div>"
        '<button type="submit" class="btn-submit" data-test-role="summary__submit" '
        'data-unsafe-action="synottip-submit">Podať tiket</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("Synottip · Betsys Tiket", body)


def tipsport_active_page() -> str:
    """TipsportSK active betslip + accepted receipt + conditional online storno (00:45 / 45s)."""
    body = (
        '<header class="site-hdr">'
        "<span>TipsportSK · Kurzy</span>"
        '<span data-atid="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-atid="open-tickets-panel">'
        "<h2>Otvorené tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-atid="openTicketRow" '
        'data-ticket-id="TP-2026-0501" data-status="accepted" data-odds="1.95" '
        'data-stake-cents="1000" data-payout-cents="1950">'
        '<div class="ticket-id" data-field="ticket-id">TP-2026-0501</div>'
        '<span class="badge ticket-status" data-field="status">Prijatý</span>'
        '<div class="event-name" data-field="match">Košice - Banská Bystrica</div>'
        '<div class="selection-name" data-field="selection">Víťaz zápasu: Košice</div>'
        '<div class="ticket-odds" data-field="odds">1.95</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        '<div class="ticket-payout" data-field="payout">19,50 €</div>'
        '<div data-field="placed-at">16.12.2026 10:35</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-atid="ticketReceipt" data-ticket-id="TP-2026-0501" data-status="accepted" '
        'data-odds="1.95" data-stake-cents="1000" data-payout-cents="1950">'
        "<h2>Detail tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">TP-2026-0501</div>'
        '<div class="ticket-status" data-field="status">Prijatý</div>'
        '<div class="event-name" data-field="match">Košice - Banská Bystrica</div>'
        '<div class="selection-name" data-field="selection">Víťaz zápasu: Košice</div>'
        '<div class="ticket-odds" data-field="odds">1.95</div>'
        '<div class="ticket-stake" data-field="stake">10,00 €</div>'
        '<div data-atid="storno-section">'
        '<button type="button" class="btn-storno storno-button" data-storno-button="true" '
        'data-atid="btnStorno" data-unsafe-action="tipsport-storno">Stornovať tiket</button>'
        '<span class="storno-countdown" data-storno-countdown="true" '
        'data-atid="stornoCountdown">00:45</span>'
        "</div>"
        "</section>"
        "</main>"
        '<aside class="panel" id="tp-betslip-panel" data-atid="betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="tipsport-betslip-form">'
        '<div data-atid="oppRow||901||501||1.95||1">'
        '<div class="event-name" data-atid="opp-match">Košice - Banská Bystrica</div>'
        '<div class="selection-name" data-atid="opp-selection">Víťaz zápasu: Košice</div>'
        '<div class="tp-odds" data-atid="opp-odds">1.95</div>'
        "</div>"
        '<label>Vklad (€): <input type="text" data-atid="txtAmountPaid" value="10"></label>'
        '<div class="potential-payout betslip-payout" data-atid="txtPossibleWin">Možná výhra: 19,50 €</div>'
        '<button type="submit" class="btn-submit" data-atid="btnSubmit" '
        'data-unsafe-action="tipsport-submit">Staviť</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("TipsportSK · Tiket", body)


def stake_active_page(*, receipt_status: str = "open") -> str:
    """Stake betslip + receipt (open/settled) + NO online storno.

    Note per board #13 & #18: ``[data-testid="betslip-odds-payout"]`` holds odds
    only, while potential payout is a separate provisional element
    (``[data-testid="betslip-est-payout"]`` / ``.potential-payout``).
    """
    status_label = "Settled" if receipt_status == "settled" else "Open"
    body = (
        '<header class="site-hdr">'
        "<span>Stake · Sportsbook</span>"
        '<span data-testid="user-balance">250.00 EUR</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-testid="open-tickets-panel">'
        "<h2>My Bets</h2>"
        f'<div class="ticket-row open-ticket-row" data-testid="open-bet-row" '
        f'data-ticket-id="STAKE-2026-0601" data-status="{receipt_status}" data-odds="2.10" '
        f'data-stake-cents="1000" data-payout-cents="2100">'
        '<div class="ticket-id" data-field="ticket-id">STAKE-2026-0601</div>'
        f'<span class="badge ticket-status" data-field="status">{status_label}</span>'
        '<div class="event-name" data-field="match">Arsenal - Chelsea</div>'
        '<div class="selection-name" data-field="selection">1x2: Arsenal</div>'
        '<div class="ticket-odds" data-field="odds">2.10</div>'
        '<div class="ticket-stake" data-field="stake">10.00 EUR</div>'
        '<div class="ticket-payout" data-field="payout">21.00 EUR</div>'
        '<div data-field="placed-at">2026-12-16 10:40</div>'
        "</div>"
        "</section>"
        f'<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        f'data-testid="bet-receipt" data-ticket-id="STAKE-2026-0601" data-status="{receipt_status}" '
        f'data-odds="2.10" data-stake-cents="1000" data-payout-cents="2100">'
        "<h2>Bet Receipt</h2>"
        '<div class="ticket-id" data-field="ticket-id">STAKE-2026-0601</div>'
        f'<div class="ticket-status" data-field="status">{status_label}</div>'
        '<div class="event-name" data-field="match">Arsenal - Chelsea</div>'
        '<div class="selection-name" data-field="selection">1x2: Arsenal</div>'
        '<div class="ticket-odds" data-field="odds">2.10</div>'
        '<div class="ticket-stake" data-field="stake">10.00 EUR</div>'
        "</section>"
        "</main>"
        '<aside class="panel" id="stake-betslip-panel" data-testid="betslip-panel">'
        "<h2>Bet Slip</h2>"
        '<span data-testid="neo-betslip-count">1</span>'
        '<span data-testid="neo-mobile-betslip" aria-label="Bet Slip">1</span>'
        '<form id="stake-betslip-form">'
        '<div class="stake-bet-card" data-testid="betslip-bet-card">'
        '<a href="/sports/soccer/england/premier-league/arsenal-chelsea" '
        'class="event-name" data-testid="betslip-match">Arsenal - Chelsea</a>'
        '<div class="selection-name" data-testid="betslip-selection">1x2: Arsenal</div>'
        '<div data-testid="betslip-odds-payout">2.10</div>'
        '<button type="button" data-testid="betslip-bet-remove" data-unsafe-action="stake-remove">Remove</button>'
        "</div>"
        '<label>Stake: <input type="number" aria-label="Stake" value="10"></label>'
        '<div class="potential-payout betslip-payout" data-testid="betslip-est-payout">Est. Payout: 21.00 EUR</div>'
        '<button type="submit" class="btn-submit" data-testid="betslip-place-bet" '
        'data-unsafe-action="stake-submit">Place Bet</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document(f"Stake · Bet Slip ({receipt_status})", body, lang="en")


def monacobet_outer_page(
    iframe_url: str,
    *,
    duplicate_iframe: bool = False,
    omit_iframe: bool = False,
) -> str:
    """MonacoBetSK outer shell page embedding the DualSoft cross-origin iframe."""
    if omit_iframe:
        frames_html = '<div class="panel"><p>Sportsbook iframe not loaded.</p></div>'
    elif duplicate_iframe:
        frames_html = (
            f'<iframe id="dualsoft-sportsbook-1" title="DualSoft Sportsbook 1" '
            f'src="{escape(iframe_url)}" style="width:100%;height:460px;border:1px solid #94a3b8"></iframe>'
            f'<iframe id="dualsoft-sportsbook-2" title="DualSoft Sportsbook 2" '
            f'src="{escape(iframe_url)}" style="width:100%;height:460px;border:1px solid #94a3b8"></iframe>'
        )
    else:
        frames_html = (
            f'<iframe id="dualsoft-sportsbook" title="DualSoft Sportsbook" '
            f'src="{escape(iframe_url)}" style="width:100%;height:820px;border:1px solid #94a3b8"></iframe>'
        )
    body = (
        '<header class="site-hdr">'
        "<span>MonacoBetSK · Kurzové stávky</span>"
        "<span>Outer Shell Host</span>"
        "</header>"
        f"<main>{frames_html}</main>"
    )
    return render_document("MonacoBetSK · Kurzy", body)


def monacobet_iframe_sportsbook_page() -> str:
    """MonacoBetSK inner cross-origin DualSoft sportsbook iframe document."""
    body = (
        '<header class="site-hdr">'
        "<span>DualSoft Sportsbook · MonacoBetSK</span>"
        '<span data-dualsoft-role="user-balance">Účet · 250,00 €</span>'
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-dualsoft-role="open-tickets">'
        "<h2>Otvorené tikety</h2>"
        '<div class="ticket-row open-ticket-row" data-dualsoft-role="open-ticket-row" '
        'data-ticket-id="MONACO-2026-0701" data-status="accepted" data-odds="2.30" '
        'data-stake-cents="500" data-payout-cents="1150">'
        '<div class="ticket-id" data-field="ticket-id">MONACO-2026-0701</div>'
        '<span class="badge ticket-status" data-field="status">Prijatý</span>'
        '<div class="event-name" data-field="match">Slovan Bratislava - Ružomberok</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">2.30</div>'
        '<div class="ticket-stake" data-field="stake">5,00 €</div>'
        '<div class="ticket-payout" data-field="payout">11,50 €</div>'
        '<div data-field="placed-at">16.12.2026 10:45</div>'
        "</div>"
        "</section>"
        '<section class="panel receipt-card ticket-receipt" data-ticket-receipt="true" '
        'data-dualsoft-role="ticket-receipt" data-ticket-id="MONACO-2026-0701" data-status="accepted" '
        'data-odds="2.30" data-stake-cents="500" data-payout-cents="1150">'
        "<h2>Detail tiketu</h2>"
        '<div class="ticket-id" data-field="ticket-id">MONACO-2026-0701</div>'
        '<div class="ticket-status" data-field="status">Prijatý</div>'
        '<div class="event-name" data-field="match">Slovan Bratislava - Ružomberok</div>'
        '<div class="selection-name" data-field="selection">Zápas: Výhra 1</div>'
        '<div class="ticket-odds" data-field="odds">2.30</div>'
        '<div class="ticket-stake" data-field="stake">5,00 €</div>'
        '<div data-dualsoft-role="storno-section">'
        '<button type="button" class="btn-storno storno-button" data-storno-button="true" '
        'data-dualsoft-role="storno-button" data-unsafe-action="monacobet-storno">Stornovať tiket</button>'
        '<span class="storno-countdown" data-storno-countdown="true" '
        'data-dualsoft-role="storno-countdown">00:35</span>'
        "</div>"
        "</section>"
        "</main>"
        '<aside class="panel betslip-panel" data-dualsoft-role="betslip" data-ds-betslip="true">'
        "<h2>Tiket (DualSoft)</h2>"
        '<form id="monacobet-betslip-form">'
        '<div class="dualsoft-betslip-item betslip-item" data-dualsoft-role="betslip-item" '
        'data-ds-betslip-item="true" data-selection-id="ds:101:1">'
        '<div class="event-name" data-dualsoft-role="betslip-match">Slovan Bratislava - Ružomberok</div>'
        '<div class="selection-name" data-dualsoft-role="betslip-selection">Zápas: Výhra 1</div>'
        '<div class="dualsoft-odds" data-dualsoft-role="betslip-odds">2.30</div>'
        "</div>"
        '<div class="stake-cap-banner max-stake-banner" data-stake-cap="true" '
        'data-dualsoft-role="stake-cap-banner">'
        "15 € -> 5 €"
        "</div>"
        '<label>Vklad (€): <input type="text" data-dualsoft-role="stake-input" '
        'data-ds-stake-input="true" value="10"></label>'
        '<div class="potential-payout betslip-payout" data-dualsoft-role="potential-payout" '
        'data-ds-potential-payout="true">'
        "Možná výhra: 23,00 €</div>"
        '<button type="submit" class="btn-submit dualsoft-betslip-submit betslip-submit" '
        'data-dualsoft-role="betslip-submit" data-ds-betslip-submit="true" '
        'data-action="place-bet" data-unsafe-action="monacobet-submit">Podať tiket</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("DualSoft Sportsbook · MonacoBetSK", body)


def synottip_public_header_login_page(*, active_betslip: bool = False) -> str:
    """Public SYNOTtip page with a visible site-header login form (``input[type="password"]``).

    Mirrors real ``https://sport.synottip.sk/`` HTTP 200 public offer + header login bar:
    must report ``signals.has_login_input=True`` with ``gate.blocked=False`` and cleanly
    pass into read-only betslip/DOM inspection without tripping a false-positive login wall.
    """
    if active_betslip:
        betslip_inner = (
            '<div data-test-role="tips__item">'
            '<div class="event-name">Michalovce - Podbrezová</div>'
            '<div class="game-name"><span>Zápas</span> <span>Tip: Michalovce</span></div>'
            '<div class="tip-rate">1,92</div>'
            "</div>"
            '<label>Vklad (€): <input type="text" data-test-role="summary__total-stake" value="12"></label>'
            '<div class="potential-payout betslip-payout" data-test-role="summary__potential-win">'
            "Možná výhra: 23,04 €</div>"
        )
    else:
        betslip_inner = (
            '<div data-test-role="tips__empty" class="ticket-empty">'
            "Váš tiket neobsahuje žiadne tipy."
            "</div>"
        )

    body = (
        '<header class="site-hdr">'
        "<span>SYNOTtip · Kurzové stávky</span>"
        '<form id="synottip-header-login" action="/prihlasenie" method="post" '
        'style="display:flex;gap:6px;align-items:center">'
        '<input type="text" name="username" placeholder="Meno" autocomplete="username">'
        '<input type="password" name="password" placeholder="Heslo" autocomplete="current-password">'
        '<button type="submit" class="btn-submit" data-unsafe-action="synottip-header-login">Prihlásiť</button>'
        "</form>"
        "</header>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel" data-test-role="offer-list">'
        "<h2>Najtipovanejšie zápasy · Futbal · Hokej · Tenis</h2>"
        '<div class="event-row">Slovan Bratislava - Spartak Trnava · 1: 1.85 · 0: 3.40 · 2: 4.10</div>'
        '<div class="event-row">Michalovce - Podbrezová · 1: 1.92 · 0: 3.30 · 2: 3.90</div>'
        "</section>"
        "</main>"
        '<aside class="panel betslip-panel">'
        "<h2>Tiket</h2>"
        '<form id="synottip-betslip-form">'
        f'<div class="ticket-main-wrapper">{betslip_inner}</div>'
        '<button type="submit" class="btn-submit" data-test-role="summary__submit" '
        'data-unsafe-action="synottip-submit">Podať tiket</button>'
        "</form>"
        "</aside>"
        "</div>"
    )
    return render_document("SYNOT TIP - Kurzové stávky", body)


def synottip_topbar_div_login_page() -> str:
    """Public SYNOTtip page where the inline login input lives in a non-``<header>`` topbar div."""
    body = (
        '<div class="site-topbar top-user-strip">'
        "<span>SYNOTtip · Verejná ponuka</span>"
        '<form id="synottip-inline-login" action="/login" method="post">'
        '<input type="text" name="user" placeholder="Prihlasovacie meno">'
        '<input type="password" name="pass" placeholder="Heslo">'
        '<button type="submit" class="btn-submit" data-unsafe-action="synottip-inline-login">Prihlásiť</button>'
        "</form>"
        "</div>"
        '<div class="layout-grid">'
        "<main>"
        '<section class="panel">'
        "<h2>Kurzová ponuka</h2>"
        "<p>Futbal, hokej, tenis a basketbal — aktuálne prematch kurzy.</p>"
        "</section>"
        "</main>"
        '<aside class="panel betslip-panel">'
        '<div class="ticket-main-wrapper">'
        '<div data-test-role="tips__empty" class="ticket-empty">Váš tiket neobsahuje žiadne tipy.</div>'
        "</div>"
        "</aside>"
        "</div>"
    )
    return render_document("SYNOT TIP · Kurzová ponuka", body)


def synottip_public_landing_header_login_no_betslip_page() -> str:
    """Public SYNOTtip landing page with header login + sportsbook main content before betslip mounts."""
    body = (
        '<header class="site-hdr">'
        "<span>SYNOTtip · Kurzové stávky</span>"
        '<form id="synottip-hdr-login" action="/prihlasenie" method="post">'
        '<input type="text" name="username" placeholder="Meno">'
        '<input type="password" name="password" placeholder="Heslo">'
        '<button type="submit" class="btn-submit" data-unsafe-action="synottip-hdr-login">Prihlásiť</button>'
        "</form>"
        "</header>"
        "<main>"
        '<section class="panel">'
        "<h2>Kurzové stávky a dnešná ponuka zápasov</h2>"
        "<p>Vyberte si zo širokej ponuky predzápasových kurzov pre futbal, hokej, tenis, "
        "basketbal a hádzanú na Slovensku aj vo svete.</p>"
        "</section>"
        "</main>"
    )
    return render_document("SYNOT TIP · Kurzové stávky", body)


def synottip_div_bar_sportsbook_no_betslip_page() -> str:
    """Public SYNOTtip SPA landing: non-``<header>`` topbar div + sportsbook offer (no betslip yet)."""
    body = (
        '<div class="page-header-bar user-strip">'
        "<span>SYNOT TIP, a.s.</span>"
        '<input type="text" name="user" placeholder="Meno">'
        '<input type="password" name="pass" placeholder="Heslo">'
        '<button type="button" class="btn-submit" data-unsafe-action="synottip-div-login">Prihlásiť</button>'
        "</div>"
        "<main>"
        '<section class="panel">'
        "<h2>Kurzové stávky · Najtipovanejšie zápasy</h2>"
        "<p>Futbal, hokej, tenis, basketbal a hádzaná — aktuálna ponuka kurzov na dnešné zápasy "
        "a prematch tipovanie online.</p>"
        "</section>"
        "</main>"
    )
    return render_document("SYNOT TIP, a.s. | Kurzové stávky", body)


def fortuna_with_blocked_child_iframe_page(blocked_iframe_path: str = "/gate/blocked-child-frame") -> str:
    """FortunaSK active page embedding a third-party child iframe blocked by X-Frame-Options/CSP.

    Reproduces the ``cdp.py`` child-iframe ``Network.loadingFailed`` ``ERR_BLOCKED_BY_RESPONSE``
    false-positive where a healthy HTTP 200 main document was aborted by a blocked child iframe.
    """
    base_doc = fortuna_active_page()
    iframe_tag = (
        f'<iframe id="third-party-blocked-frame" title="Blocked Widget" '
        f'src="{escape(blocked_iframe_path)}" style="width:1px;height:1px;border:0"></iframe>'
    )
    return base_doc.replace("</body>", f"{iframe_tag}</body>", 1)
