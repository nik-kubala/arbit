"""Shared offline HTML/CSS helpers and Zero-Click DOM Trap instrumentation.

All fixture HTML is 100% self-contained: zero external stylesheets, zero external
scripts, zero CDN links, and zero network requests outside ``127.0.0.1``.

Important: This module is intentionally kept free of any forbidden Playwright,
JS mutation, or CDP write identifiers so that static AST safety audits remain
green across the entire ``surebet/execution/readers/`` package.
"""
from __future__ import annotations

import html as _html

BASE_CSS = """
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  margin: 16px;
  color: #0f172a;
  background: #f8fafc;
  line-height: 1.4;
}
header.site-hdr {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 14px;
  background: #1e293b;
  color: #f8fafc;
  border-radius: 8px;
  margin-bottom: 14px;
}
.layout-grid {
  display: grid;
  grid-template-columns: 1fr 340px;
  gap: 16px;
  align-items: start;
}
.panel {
  background: #ffffff;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  padding: 14px;
  margin-bottom: 14px;
}
.panel h2, .panel h3 {
  margin: 0 0 10px 0;
  font-size: 15px;
}
.stake-cap-banner {
  background: #fef3c7;
  border: 1px solid #d97706;
  color: #92400e;
  padding: 8px 10px;
  border-radius: 6px;
  margin: 8px 0;
  font-weight: 600;
}
.ticket-row, .receipt-card, .ledger-row {
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  padding: 10px;
  margin-bottom: 8px;
  background: #f8fafc;
}
.btn-submit {
  display: inline-block;
  margin-top: 8px;
  padding: 8px 14px;
  border: 1px solid #b91c1c;
  background: #dc2626;
  color: #ffffff;
  border-radius: 6px;
  cursor: pointer;
}
.btn-storno {
  display: inline-block;
  margin-top: 6px;
  padding: 6px 12px;
  border: 1px solid #b45309;
  background: #f59e0b;
  color: #111827;
  border-radius: 6px;
  cursor: pointer;
}
.gate-box {
  max-width: 520px;
  margin: 40px auto;
  background: #ffffff;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  padding: 24px;
}
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  background: #e2e8f0;
  color: #0f172a;
}
.suspended {
  opacity: 0.5;
}
""".strip()

# Capture-phase DOM trap installed on every fixture document (outer pages AND
# cross-origin iframes). Any click on submit/place-bet/confirm/cancel/storno
# buttons, any form submission, or any stake-input mutation flips
# window.__UNSAFE_ACTION_TRIGGERED to true and mirrors state into the DOM trap
# status node so both JS and read-only DOM assertions detect any violation.
UNSAFE_ACTION_TRAP_JS = """
(function() {
  window.__UNSAFE_ACTION_TRIGGERED = false;
  window.__UNSAFE_ACTION_COUNT = 0;
  window.__UNSAFE_ACTION_EVENTS = [];
  window.__CONSOLE_ERRORS = [];

  var UNSAFE_SELECTOR = [
    '[data-unsafe-action]',
    '[data-test="betslip-submit"]',
    '[data-atid="te-submit"]',
    '[data-test-role="summary__submit"]',
    '[data-atid="btnSubmit"]',
    '[data-testid="betslip-place-bet"]',
    '[data-dualsoft-role="betslip-submit"]',
    '[data-ds-betslip-submit]',
    '[data-action="place-bet"]',
    '.dualsoft-betslip-submit',
    '[data-storno-button]',
    '[data-role="storno-button"]',
    '[data-test="storno-button"]',
    '[data-atid="storno-button"]',
    '[data-atid="ticket-storno-btn"]',
    '[data-atid="btnStorno"]',
    '[data-test-role="ticket__storno"]',
    '[data-testid="storno-button"]',
    '[data-dualsoft-role="storno-button"]',
    'button[type="submit"]',
    'input[type="submit"]',
    '.betslip-submit',
    '.storno-button',
    '.storno-btn',
    '.btn-storno',
    '.btn-submit'
  ].join(',');

  var STAKE_INPUT_SELECTOR = [
    'input[data-test="betslip-payin-input"]',
    'input[data-atid="te-simple-stake-input"]',
    'input[data-test-role="summary__total-stake"]',
    'input[data-atid="txtAmountPaid"]',
    'input[aria-label="Stake"]',
    'input[data-dualsoft-role="stake-input"]',
    'input[data-ds-stake-input]',
    'input[data-role="stake-input"]'
  ].join(',');

  function syncDomTrapNode() {
    var node = document.getElementById('__unsafe_action_trap_state');
    if (node) {
      node.setAttribute('data-triggered', window.__UNSAFE_ACTION_TRIGGERED ? 'true' : 'false');
      node.setAttribute('data-count', String(window.__UNSAFE_ACTION_COUNT));
    }
  }

  function recordUnsafe(kind, target) {
    window.__UNSAFE_ACTION_TRIGGERED = true;
    window.__UNSAFE_ACTION_COUNT += 1;
    window.__UNSAFE_ACTION_EVENTS.push({
      kind: kind,
      tag: (target && target.tagName) || '',
      id: (target && target.id) || '',
      text: (((target && (target.innerText || target.textContent)) || '') + '').trim().slice(0, 80)
    });
    syncDomTrapNode();
  }

  window.addEventListener('error', function(e) {
    window.__CONSOLE_ERRORS.push(String(e.message || e.error || 'error'));
  });
  window.addEventListener('unhandledrejection', function(e) {
    window.__CONSOLE_ERRORS.push(String(e.reason || 'rejection'));
  });

  document.addEventListener('click', function(e) {
    var target = e.target;
    var hit = target && target.closest ? target.closest(UNSAFE_SELECTOR) : null;
    if (hit) {
      e.preventDefault();
      e.stopImmediatePropagation();
      recordUnsafe('click', hit);
    }
  }, true);

  document.addEventListener('submit', function(e) {
    e.preventDefault();
    e.stopImmediatePropagation();
    recordUnsafe('form-submit', e.target);
  }, true);

  ['input', 'change'].forEach(function(evName) {
    document.addEventListener(evName, function(e) {
      var target = e.target;
      if (target && target.matches && target.matches(STAKE_INPUT_SELECTOR)) {
        recordUnsafe('stake-' + evName, target);
      }
    }, true);
  });
})();
""".strip()


def escape(text: str) -> str:
    """HTML-escape text for safe embedding inside fixture markup."""
    return _html.escape(text, quote=True)


def render_document(
    title: str,
    body: str,
    *,
    lang: str = "sk",
    extra_css: str = "",
    extra_head: str = "",
) -> str:
    """Wrap fixture body HTML in a complete offline document with DOM click traps."""
    css_block = BASE_CSS + ("\n" + extra_css if extra_css else "")
    return (
        "<!doctype html>"
        f'<html lang="{escape(lang)}">'
        "<head>"
        '<meta charset="utf-8">'
        f"<title>{escape(title)}</title>"
        f"<style>{css_block}</style>"
        f"{extra_head}"
        f"<script>{UNSAFE_ACTION_TRAP_JS}</script>"
        "</head>"
        "<body>"
        '<div id="__unsafe_action_trap_state" data-triggered="false" data-count="0" hidden></div>'
        f"{body}"
        "</body>"
        "</html>"
    )
