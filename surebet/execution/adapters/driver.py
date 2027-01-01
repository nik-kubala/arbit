"""Active browser driver abstraction for Phase B execution adapters.

Provides:
- ``BrowserDriver`` / ``BrowserElement`` runtime-checkable protocols so adapters
  run identically on real headless Chromium (Playwright sync ``Page`` OR pure-stdlib
  active CDP) and deterministic in-memory fake drivers in unit tests.
- ``PlaywrightPageDriver``: wraps any Playwright sync ``Page`` with zero DOM mutation
  for inspection/screenshots and explicit single-action clicks/fills.
- ``ActiveCdpPageDriver``: pure-stdlib active CDP Chromium driver for minimal
  environments (e.g. Debian 13 ``/usr/bin/python3`` + ``/usr/bin/chromium``),
  completely separate from ``surebet/execution/readers/cdp.py`` (which remains
  100% AST-verified read-only and untouched).
"""
from __future__ import annotations

import base64
import errno
import hashlib
import html.parser
import json
import math
import os
import re
import socket
import stat
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable
from urllib.parse import urlsplit

from ...session_balance import MAX_SESSION_NODES, cdp_session_attributes
from ..journal import ExecutionError
from ..readers.cdp import _LOGGED_OUT_JS_DIALOG_RE
from ..readers.models import sanitize_text

_URL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RESERVED_CDP_PORTS: frozenset[int] = frozenset({9222, 9223})

# Hit-target guard: deterministic elementFromPoint validation (no force, no JS clicks).
# Shared by Playwright (locator.evaluate) and active CDP (Runtime.callFunctionOn).
# Args: (el, [cx, cy]) in viewport CSS pixels.
# Returns {ok, reason, occluder?: {tag, class_tokens[], role?, data_test?},
#          portal?: {present, host_tag?, host_class_tokens[], marker?}, close?: {present, tag?, class_tokens[]}}.
# Evidence is STRICTLY allowlisted static token shapes (tag / class tokens / role / data-test),
# never PII, text, URL, dynamic ids, outerHTML, input values, or cookies.
# Order matters: ancestor trick is rejected by walking the hit path UP from the hit
# node to the document — el must be hit itself or an ancestor of hit.
_HIT_TEST_JS = (
    "(el, pt) => { const cx = pt[0], cy = pt[1];"
    " const TOKEN = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;"
    " const promo = ['bonus-popup-toast', 'bonus-manager-popup-root'];"
    " const names = ['close', 'close-x', 'modal-close', 'dialog-close', 'promo-close', 'btn-close'];"
    " const allowed = [...promo, 'modal-overlay', 'modal', 'overlay', 'dialog', 'backdrop', 'portal-root', ...names];"
    " const tokens = (v, n) => typeof v === 'string' ? v.split(/\\s+/).filter(t => allowed.includes(t)).slice(0, n) : [];"
    " const marker = (n) => { if (!n || n.nodeType !== 1) return null;"
    " const out = {tag: String(n.tagName || '').toLowerCase().slice(0, 32), class_tokens: tokens(n.className && n.className.baseVal !== undefined ? n.className.baseVal : n.className, 6)};"
    " const role = typeof n.getAttribute === 'function' ? n.getAttribute('role') : null;"
    " if (role && TOKEN.test(role)) out.role = role;"
    " const dt = typeof n.getAttribute === 'function' ? n.getAttribute('data-test') : null;"
    " if (dt && TOKEN.test(dt)) out.data_test = dt;"
    " return out; };"
    " const scope = (n) => { const cand = []; for (let x = n; x && x !== document && x !== window; x = x.parentElement || x.getRootNode?.().host || null) {"
    " if (x.nodeType !== 1) break; const cs = getComputedStyle(x);"
    " if (x.tagName === 'DIALOG' || x.hasAttribute?.('popover') || (cs.position === 'fixed' &&"
    " (promo.some(t => x.classList.contains(t)) || /modal|dialog|overlay|portal|backdrop/.test(String(x.className || '').toLowerCase())))) cand.push(x); }"
    " return cand[0] || null; };"
    # Descendants can override inherited pointer-events and visibility, not opacity or inert.
    " const blocked = (target) => {"
    " for (let n = target; n; n = n.parentElement || n.getRootNode?.().host || null) {"
    " if (n.inert) return 'inert';"
    " if (n.matches(':disabled,[aria-disabled=true]')) return 'disabled';"
    " const cs = getComputedStyle(n);"
    " if (cs.opacity === '0') return 'opacity-zero';"
    " if (n === target && cs.visibility !== 'visible') return 'visibility-hidden';"
    " if (n === target && cs.pointerEvents === 'none') return 'pointer-events-none';"
    " } return null; };"
    " const closeOf = (sc) => { let found = null;"
    " for (const x of sc.querySelectorAll('button,[role=button]')) {"
    " const classes = names.filter(t => x.classList.contains(t));"
    " if (!classes.length && !names.includes(x.getAttribute('data-test'))"
    " && !x.matches('[aria-label=close i],[aria-label=zavrieť i]')) continue;"
    " if (blocked(x) || scope(x) !== sc) continue;"
    " const r = x.getBoundingClientRect();"
    " if (!r.width || !r.height || !x.contains(document.elementFromPoint(r.left+r.width/2, r.top+r.height/2))) continue;"
    " if (found) return null;"
    " found = {tag:['button','div','span','a','input'].includes(x.localName) ? x.localName : 'other', class_tokens:classes};"
    " } return found; };"
    " const fail = (reason, hit) => { const out = {ok:false, reason};"
    " if (hit) { out.occluder = marker(hit); const sc = scope(hit);"
    " if (sc) { out.portal = {present:true, host_tag: String(sc.tagName || '').toLowerCase().slice(0, 32), host_class_tokens: tokens(String(sc.className || ''), 6)};"
    " const cl = closeOf(sc); out.close = cl ? {present:true, tag: cl.tag, class_tokens: cl.class_tokens} : {present:false}; }"
    " else { out.portal = {present:false}; out.close = {present:false}; } }"
    " return out; };"
    " if (!el || !el.isConnected) return fail('detached', null);"
    " const reason = blocked(el); if (reason) return fail(reason, null);"
    " const r = el.getBoundingClientRect();"
    " if (!r || !(r.width > 0) || !(r.height > 0)) return fail('no-box', null);"
    " if (cx < r.left - 1 || cx > r.right + 1 || cy < r.top - 1 || cy > r.bottom + 1)"
    " return fail('moved-or-clipped', null);"
    " if (cx < 0 || cy < 0 || cx >= window.innerWidth || cy >= window.innerHeight)"
    " return fail('clipped', null);"
    " let hit = null;"
    " try { hit = document.elementFromPoint(cx, cy); }"
    " catch (e) { return fail('hit-error', null); }"
    " if (!hit) return fail('no-hit', null);"
    " for (let n = hit; n; n = n.parentElement || n.getRootNode?.().host || null) {"
    " if (n === el) return {ok:true, reason:'ok'};"
    " if (n === document || n === window) break; }"
    " return fail('occluded', hit); }"
)
# Never read a value to decide whether it is safe to read.
_FIELD_JS = r"""el => {
    if (!el.isConnected || !(el instanceof HTMLInputElement) ||
        !['text','number','tel'].includes(el.type) || el.matches(':autofill')) return false;
    const auto = (el.getAttribute('autocomplete') ?? el.form?.getAttribute('autocomplete') ?? '').trim();
    if (auto && !/^off$/i.test(auto)) return false;
    const sensitive = /password|passwd|passcode|otp|one.time|verification|security.code|2fa|mfa|(?<!\bs)pin\b|cvv|cvc|heslo|overovací/i;
    return !['id','name','aria-label','placeholder','title','data-test','data-atid']
        .some(k => sensitive.test(el.getAttribute(k) || ''));
}"""
_READ_FIELD = "(el) => (" + _FIELD_JS + ")(el) ? el.value : ''"
# CDP binds the resolved node as `this`; Playwright passes it as the first argument.
_CDP_HIT_TEST = "function(pt){return (" + _HIT_TEST_JS + ")(this, pt)}"
_CDP_READ_FIELD = "function(){return (" + _READ_FIELD + ")(this)}"

# One isolated pointer, one native gesture. No DOM writes or global registry. Keep the
# proof in the renderer; only an explicit safe field read returns input content.
_FENCE_JS = r"""(el, [x, y, parent]) => {
    const safeField = """ + _FIELD_JS + r""";
    const names = /^(?:id|type|role|href|xlink:href|for|title|alt|name|target|form|formaction|formmethod|action|disabled|readonly|inert|hidden|autocomplete|inputmode|placeholder|aria-.*|data-(?:test.*|atid|.*id|game-state|unsafe-action|harness-trap|action))$/;
    const meaning = n => {
        const attrs = n.getAttributeNames().filter(k => names.test(k)).sort()
            .map(k => [k, n.getAttribute(k)]);
        const control = n === el || n.matches('a,button,label,[role=button],[role=link],[onclick],[data-action]');
        let label = '';
        if (control && !n.matches('input,textarea,select,iframe') && !n.isContentEditable) {
            const fields = 'input,textarea,select,[contenteditable]';
            if (!n.querySelector(fields)) {
                label = n.innerText ?? n.textContent;
            } else {
                if (n === el) throw Error();
                // A wrapping label or action container can have sibling fields.
                const walker = document.createTreeWalker(n, NodeFilter.SHOW_TEXT, {
                    acceptNode: t => t.parentElement.closest(fields) ?
                        NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT
                });
                while (walker.nextNode()) label += walker.currentNode.data;
            }
        }
        return JSON.stringify([attrs, label]);
    };
    const rect = () => {
        const r = el.getBoundingClientRect();
        return [r.left, r.top, r.width, r.height];
    };
    const box = rect();
    const leaf = document.elementFromPoint(x, y);
    const path = [];
    if (!leaf || !el.contains(leaf)) throw Error();
    for (let n = leaf; n && n !== el; n = n.parentElement)
        if (n.matches('a[href],button,label,input,textarea,select,iframe,[role=button],[role=link],[tabindex],[data-unsafe-action],[data-harness-trap],[contenteditable]') ||
            n.onclick || n.onmousedown || n.onpointerdown) throw Error();
    for (let n = leaf; n; n = n.parentElement)
        path.push([n, meaning(n), n.onclick, n.onpointerdown, n.onmousedown]);
    // A submitter can be outside its form. Bind the actual owner and resolved
    // destination, not just the button's form attribute or the form's id.
    const form = el.form;
    const expectsSubmit = !!form && el.matches('button,input') && el.type === 'submit';
    const isSafeInput = !parent && !expectsSubmit && safeField(el) && !el.readOnly;
    let step = 0, rejected = false, armed = false, editing = false, wrote = false, timer, click, submitted = false, pendingInput, selectKey;
    const boxUnchanged = () => {
        const cur = rect();
        if (!cur.some((v,i) => v !== box[i])) return true;
        // Allow only tiny concentric focus-border shifts on verified non-submit inputs.
        if (!isSafeInput || !(editing || (armed && step >= 2) || document.activeElement === el)) return false;
        const dx = Math.abs(cur[0] - box[0]), dy = Math.abs(cur[1] - box[1]);
        const dw = Math.abs(cur[2] - box[2]), dh = Math.abs(cur[3] - box[3]);
        const ocx = box[0] + box[2] / 2, ocy = box[1] + box[3] / 2;
        const ncx = cur[0] + cur[2] / 2, ncy = cur[1] + cur[3] / 2;
        return dx <= 2 && dy <= 2 && dw <= 4 && dh <= 4 &&
            Math.abs(ncx - ocx) <= 0.5 && Math.abs(ncy - ocy) <= 0.5 &&
            x >= cur[0] && x <= cur[0] + cur[2] && y >= cur[1] && y <= cur[1] + cur[3];
    };
    const destination = () => JSON.stringify([
        form.action, form.target, form.method, form.enctype, form.noValidate,
        el.formAction, el.formTarget, el.formMethod, el.formEnctype, el.formNoValidate,
        document.querySelector('base[target]')?.target
    ]);
    const originalDestination = expectsSubmit ? destination() : null;
    const ownerIsValid = () => form instanceof HTMLFormElement && form.isConnected &&
        typeof form.action === 'string' && typeof form.target === 'string' &&
        typeof form.method === 'string' && typeof form.enctype === 'string' &&
        typeof form.noValidate === 'boolean' && destination() === originalDestination;
    // A SPA can reprice siblings without changing the submit button. Keep this
    // snapshot inside the renderer: only booleans may cross the CDP boundary.
    let slip, originalSlip, watcher, expires, slipWall, slipMono, slipUntil;
    let stornoUntil, stornoWall, stornoMonotonic;
    function invalidateSlip() {
        rejected = true;
        watcher.disconnect();
    }
    const wager = () => JSON.stringify([slip.innerText, slip.innerHTML,
        Array.from(slip.querySelectorAll('input,textarea,select'), n => [n.value, n.checked])]);
    // CDP delivery can lag the client check. Use only this renderer's clock,
    // including at pointerdown, click and native form submission.
    const timely = () => {
        const mono = performance.now(), wall = Date.now();
        if (!(slipWall <= wall && wall < expires && slipMono <= mono && mono < slipUntil)) return false;
        slipWall = wall;
        slipMono = mono;
        slipUntil = Math.min(slipUntil, mono + (expires - wall));
        return true;
    };
    const valid = () => {
        if (stornoUntil !== undefined) {
            const wall = Date.now();
            if (rejected || !(stornoWall <= wall && wall < stornoUntil && performance.now() < stornoMonotonic)) {
                rejected = true;
                return false;
            }
            stornoWall = wall;
        }
        if (slip && (rejected || !timely() || watcher.takeRecords().length || !slip.isConnected || wager() !== originalSlip)) {
            invalidateSlip();
            return false;
        }
        if (el.form !== form || (expectsSubmit && (el.type !== 'submit' || !ownerIsValid()))) return false;
        if (!el.isConnected || !el.contains(leaf) || document.elementFromPoint(x,y) !== leaf ||
            !boxUnchanged()) return false;
        let n = leaf;
        for (const [original, signature, click, pointer, mouse] of path) {
            if (n !== original || meaning(n) !== signature || n.onclick !== click ||
                n.onpointerdown !== pointer || n.onmousedown !== mouse ||
                n.matches(':disabled,[aria-disabled=true],[inert]') ||
                getComputedStyle(n).opacity === '0') return false;
            n = n.parentElement;
        }
        const visible = !n && getComputedStyle(el).visibility === 'visible' &&
            getComputedStyle(el).pointerEvents !== 'none';
        if (slip && !timely()) {
            invalidateSlip();
            return false;
        }
        return visible;
    };
    const editable = () => valid() && (parent || (safeField(el) && !el.readOnly));
    const focused = () => !rejected && editable() && document.activeElement === el && document.hasFocus();
    const keys = ['keydown','keyup','beforeinput','input','blur'];
    // Blink can send the default insertion to a different field if a handler
    // moves focus during beforeinput. Cancel that original event synchronously.
    function lostFocus(e) {
        if (e.isTrusted && (e.target === el || e.target === window)) {
            rejected = true;
            pendingInput?.preventDefault();
        }
    }
    function beforeDefault(e) {
        if (!e.isTrusted) return;
        try {
            if (!parent && e.target === el && focused()) return;
        } catch {}
        rejected = true;
        e.preventDefault();
    }
    function keyboard(e) {
        if (!e.isTrusted) return;
        if (e.type === 'blur') return lostFocus(e);
        try {
            if (!parent && e.target === el && focused()) {
                if (e.type === 'keydown' && e.key === 'a') selectKey = e;
                if (e.type === 'beforeinput') pendingInput = e;
                if (e.type === 'input') wrote = true;
                return;
            }
        } catch {}
        rejected = true;
        e.preventDefault();
        e.stopImmediatePropagation();
    }
    const events = ['pointerdown','mousedown','pointerup','mouseup','click'];
    const watched = [...events, 'auxclick', 'dblclick', 'contextmenu', 'submit'];
    function capture(e) {
        if (!e.isTrusted && e.type !== 'submit' && e.type !== 'click') return;
        try {
            if (e.isTrusted && e.type === 'submit' && !parent && !rejected && expectsSubmit && !submitted &&
                step === events.length && click.eventPhase === Event.NONE && !click.defaultPrevented &&
                e.submitter === el && e.target === form && valid()) {
                submitted = true;
                watcher?.disconnect();
                return;
            }
            // Blink rounds PointerEvent coordinates via float32 (~3e-5px) in top frame
            // and snaps fractional iframe offsets to device pixels.
            const at = (actual, expected) => Math.abs(actual - expected) < (window !== window.top ? 1 : 0.01);
            if (e.isTrusted && !parent && !rejected && e.type === events[step] && e.button === 0 &&
                at(e.clientX, x) && at(e.clientY, y) && e.target === leaf &&
                document.elementFromPoint(e.clientX, e.clientY) === leaf &&
                e.composedPath().includes(el) && valid()) {
                if (e.type === 'click') {
                    click = e;
                    // A delivered SPA action may immediately replace the slip.
                    if (!expectsSubmit) watcher?.disconnect();
                }
                step++;
                return;
            }
        } catch {}
        rejected = true;
        e.preventDefault();
        e.stopImmediatePropagation();
    }
    function stop() {
        watcher?.disconnect();
        clearTimeout(timer);
        for (const name of watched) window.removeEventListener(name, capture, true);
        for (const name of keys) window.removeEventListener(name, keyboard, true);
        window.removeEventListener('blur', lostFocus, true);
        window.removeEventListener('beforeinput', beforeDefault);
        el.removeEventListener('beforeinput', beforeDefault);
        pendingInput = selectKey = null;
        armed = editing = false;
    }
    return (op, node) => {
        if (op === 'stop') {
            try {
                return armed && !rejected && (parent ? step === 0 && valid() :
                    step === events.length && submitted === expectsSubmit);
            } finally {
                stop();
            }
        }
        if (op === 'cancel') { rejected = true; return true; }
        if (op === 'field') {
            if (!editable()) return false;
            window.addEventListener('blur', lostFocus, true);
            timer = setTimeout(stop, 6500);
            return true;
        }
        if (op === 'read') return !parent && focused() ? el.value : '';
        if (op === 'edit') {
            if (editing || !focused()) return false;
            editing = true;
            clearTimeout(timer);
            timer = setTimeout(stop, 6500);
            window.addEventListener('beforeinput', beforeDefault);
            // A target listener can stop bubbling. An earlier immediate stop
            // still prevents this check; never infer delivery from it.
            el.addEventListener('beforeinput', beforeDefault);
            for (const name of keys)
                window.addEventListener(name, keyboard, {capture:true, passive:false});
            return true;
        }
        if (op === 'focused') return editing && focused();
        if (op === 'selected') return editing && focused() && (parent ||
            (selectKey && !selectKey.defaultPrevented && (el.type === 'number' ||
            (el.selectionStart === 0 && el.selectionEnd === el.value.length))));
        if (op === 'empty') return editing && focused() && (parent || !el.value);
        if (op === 'finish') {
            const ok = editing && focused() && (parent || wrote || !el.value);
            stop();
            return ok;
        }
        if (op?.stornoUntil !== undefined) {
            if (armed || parent || slip || stornoUntil !== undefined ||
                !Number.isFinite(op.stornoUntil) || !Number.isFinite(op.remainingMs)) return false;
            stornoWall = Date.now();
            stornoUntil = Math.floor(op.stornoUntil * 1000);
            stornoMonotonic = performance.now() + Math.min(op.remainingMs, stornoUntil - stornoWall);
            return valid();
        }
        if (Number.isFinite(op?.bindSlip) && !slip && !armed && !parent && node?.isConnected) {
            expires = Math.floor(op.bindSlip * 1000);
            slipMono = performance.now();
            slipWall = Date.now();
            slipUntil = slipMono + (expires - slipWall);
            slip = node;
            // Reject even transient repaint/revert between asynchronous final reads.
            watcher = new MutationObserver(invalidateSlip);
            watcher.observe(slip, {subtree:true, childList:true, characterData:true, attributes:true});
            timer = setTimeout(invalidateSlip, 6500);
            originalSlip = wager();
            return valid();
        }
        if (op === 'inSlip') return !!slip && slip.contains(node) && valid();
        if (op?.stakeCents) {
            const value = String(node.value).trim().replace(',', '.');
            return !!slip && slip.contains(node) && /^\d+(?:\.0{1,2})?$/.test(value) &&
                Number(value) * 100 === op.stakeCents && valid();
        }
        if (op === 'same') return el === node && valid();
        if (!valid()) return false;
        if (op === 'check') return true;
        const offset = {x:x-box[0]-el.clientLeft, y:y-box[1]-el.clientTop};
        if (op === 'offset') return offset;
        if (op !== 'arm' || armed) return false;
        armed = true;
        clearTimeout(timer);
        // A suspended CDP client may still send mouseReleased after the timeout.
        // Keep rejecting events until explicit teardown, never detach on timeout.
        if (slip) {
            expires = Math.min(expires, slipWall + 500);
            slipUntil = Math.min(slipUntil, slipMono + 500);
        }
        if (stornoUntil !== undefined) timer = setTimeout(() => { rejected = true; }, 6500);
        else timer = slip ? setTimeout(invalidateSlip, 500) : setTimeout(stop, 6500);
        for (const name of watched)
            window.addEventListener(name, capture, {capture:true, passive:false});
        // Playwright's click position uses CSS borders. Input clientLeft can
        // include padding even when the element is not scrollable.
        const style = getComputedStyle(el);
        return {x:parseFloat(style.borderLeftWidth), y:parseFloat(style.borderTopWidth)};
    };
}"""


class BrowserDriverError(ExecutionError):
    """Raised on browser transport, navigation, or unsafe URL errors."""


class CdpCommandTimeoutError(TimeoutError):
    """First CDP command timeout; deliberately not a BrowserDriverError.

    Keeping the old TimeoutError topology prevents adapter BrowserDriverError
    handlers from turning a lost transport into an empty DOM or stale URL.
    Carries only the method and elapsed milliseconds, never params or payloads.
    """

    def __init__(self, message: str, *, method: str, elapsed_ms: int) -> None:
        super().__init__(message)
        self.cdp_method: str = str(method)
        self.elapsed_ms: int = int(elapsed_ms)


class CdpConnectionLostError(BrowserDriverError):
    """Later use of a transport broken by the first CDP timeout."""

    def __init__(self, message: str, *, method: str, elapsed_ms: int) -> None:
        super().__init__(message)
        self.cdp_method: str = str(method)
        self.elapsed_ms: int = int(elapsed_ms)


class ElementClickInterceptedError(BrowserDriverError):
    """Certified pre-press hit-target failure only. Never raised after dispatch.

    Carries typed, allowlisted evidence for HitBase (see ``detail`` / ``to_dict``):
    ``reason``, viewport center ``cx``/``cy``, and — when the occluder was
    identified — ``occluder`` / ``portal`` / ``close`` markers built ONLY from
    static token shapes (tag / class tokens / role / data-test). Never includes
    PII, text, URL, dynamic ids, outerHTML, input values, or cookies.
    Subclass of ``BrowserDriverError`` so existing ``except Exception`` paths in
    base.py (submit/storno -> UNCERTAIN, zero retry) keep catching it; HitBase
    should match this subclass BEFORE the generic ``BrowserDriverError``.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = "occluded",
        cx: Optional[int] = None,
        cy: Optional[int] = None,
        occluder: Optional[dict[str, Any]] = None,
        portal: Optional[dict[str, Any]] = None,
        close: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.reason: str = str(reason) if reason else "occluded"
        self.cx: Optional[int] = cx
        self.cy: Optional[int] = cy
        self.occluder: Optional[dict[str, Any]] = dict(occluder) if isinstance(occluder, Mapping) else None
        self.portal: Optional[dict[str, Any]] = dict(portal) if isinstance(portal, Mapping) else None
        self.close: Optional[dict[str, Any]] = dict(close) if isinstance(close, Mapping) else None

    @property
    def detail(self) -> dict[str, Any]:
        """Typed detail consumed by HitBase (stable keys)."""
        return {
            "reason": self.reason,
            "cx": self.cx,
            "cy": self.cy,
            "occluder": dict(self.occluder) if self.occluder else None,
            "portal": dict(self.portal) if self.portal else None,
            "close": dict(self.close) if self.close else None,
        }

    def to_dict(self) -> dict[str, Any]:
        out = {"type": "ElementClickInterceptedError", **self.detail}
        return out


class UnsafeNavigationUrlError(BrowserDriverError):
    """Raised when a non-http(s), credential-bearing, or malformed URL is supplied."""


def assert_safe_http_url(url: Any) -> str:
    """Validate strictly that ``url`` is a clean ``http://`` or ``https://`` URL without credentials."""
    if not isinstance(url, str) or not url:
        raise UnsafeNavigationUrlError("Navigation URL must be a non-empty http:// or https:// string")
    if _URL_CTRL_RE.search(url) or url != url.strip():
        raise UnsafeNavigationUrlError("Navigation URL must not contain control chars or surrounding whitespace")
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise UnsafeNavigationUrlError(
            f"Forbidden navigation URL scheme {scheme!r}: only http:// and https:// are permitted"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UnsafeNavigationUrlError("Navigation URL must not contain embedded credentials")
    if not parsed.hostname:
        raise UnsafeNavigationUrlError(f"Navigation URL missing hostname: {sanitize_text(url)!r}")
    try:
        _ = parsed.port
    except ValueError:
        raise UnsafeNavigationUrlError(f"Navigation URL has invalid port: {sanitize_text(url)!r}") from None
    return url


@dataclass(frozen=True)
class BoundingBox:
    """Viewport bounding box of a visible DOM element in CSS pixels."""

    x: float
    y: float
    width: float
    height: float

    def __post_init__(self) -> None:
        for name in ("x", "y", "width", "height"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"BoundingBox.{name} must be a finite number, got {val!r}")

    @property
    def is_valid(self) -> bool:
        return self.width > 0 and self.height > 0

    @property
    def center_xy(self) -> tuple[int, int]:
        return (
            int(round(float(self.x) + float(self.width) / 2.0)),
            int(round(float(self.y) + float(self.height) / 2.0)),
        )


@dataclass(frozen=True)
class NavigationResponse:
    """Safe HTTP metadata captured from a main-document navigation."""

    url: str
    status: Optional[int] = None
    headers: Mapping[str, str] = field(default_factory=dict)
    redirect_chain: tuple[dict[str, Any], ...] = ()
    content_type: str = ""
    error_text: str = ""
    logged_out_alert: bool = False

    def to_response_meta(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "status": self.status,
            "headers": dict(self.headers),
            "redirect_chain": [dict(hop) for hop in self.redirect_chain],
            "content_type": self.content_type or self.headers.get("content-type", ""),
            "error_text": self.error_text,
            **({"javascript_dialog": {"logged_out_alert": True}} if self.logged_out_alert else {}),
            "is_subresource": False,
        }


@runtime_checkable
class BrowserElement(Protocol):
    """Minimal interactive + read element handle for active browser execution adapters."""

    def is_visible(self) -> bool: ...
    def is_enabled(self) -> bool: ...
    def inner_text(self) -> str: ...
    def text_content(self) -> Optional[str]: ...
    def input_value(self) -> str: ...
    def get_attribute(self, name: str) -> Optional[str]: ...
    def outer_html(self) -> str: ...
    def bounding_box(self) -> Optional[BoundingBox]: ...
    def scroll_into_view(self) -> None: ...
    def click(self, *, timeout_ms: int = 5000) -> None: ...
    def assert_hit_target(self) -> None: ...
    def fill(self, value: str, *, timeout_ms: int = 5000) -> None: ...
    def query_all(self, selector: str) -> list[BrowserElement]: ...


@runtime_checkable
class BrowserDriver(Protocol):
    """Minimal browser page abstraction supporting Playwright, active CDP, and unit-test fakes."""

    @property
    def url(self) -> str: ...

    def title(self) -> str: ...
    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse: ...
    def query_all(self, selector: str) -> list[BrowserElement]: ...
    def screenshot(self, *, full_page: bool = False) -> bytes: ...
    def outer_html(self, selector: Optional[str] = None) -> str: ...
    def wait_ms(self, ms: int) -> None: ...
    def readonly_page_view(self) -> Any: ...


# ---------------------------------------------------------------------------
# Read-only Page/Locator shim for ``surebet.execution.readers.waf.detect_access_gate``
# ---------------------------------------------------------------------------


class _ReadOnlyElementLocatorShim:
    """Strictly read-only Playwright-compatible Locator shim over ``BrowserElement`` list."""

    def __init__(
        self,
        resolver: Any,
        *,
        index: Optional[int] = None,
    ) -> None:
        self._resolver = resolver
        self._index = index

    def _elements(self) -> list[BrowserElement]:
        try:
            items = list(self._resolver())
        except Exception:
            return []
        if self._index is not None:
            if 0 <= self._index < len(items):
                return [items[self._index]]
            return []
        return items

    def _first_element(self) -> Optional[BrowserElement]:
        items = self._elements()
        return items[0] if items else None

    def count(self) -> int:
        return len(self._elements())

    def nth(self, index: int) -> _ReadOnlyElementLocatorShim:
        return _ReadOnlyElementLocatorShim(self._resolver, index=index)

    @property
    def first(self) -> _ReadOnlyElementLocatorShim:
        return self.nth(0)

    def locator(self, selector: str) -> _ReadOnlyElementLocatorShim:
        def _sub() -> list[BrowserElement]:
            out: list[BrowserElement] = []
            for el in self._elements():
                try:
                    out.extend(el.query_all(selector))
                except Exception:
                    continue
            return out

        return _ReadOnlyElementLocatorShim(_sub)

    def is_visible(self) -> bool:
        el = self._first_element()
        if el is None:
            return False
        try:
            return bool(el.is_visible())
        except Exception:
            return False

    def is_enabled(self) -> bool:
        el = self._first_element()
        if el is None:
            return False
        try:
            return bool(el.is_enabled())
        except Exception:
            return False

    def is_disabled(self) -> bool:
        return not self.is_enabled()

    def inner_text(self, *, timeout: Optional[int] = None) -> str:
        del timeout
        el = self._first_element()
        if el is None:
            return ""
        try:
            return str(el.inner_text() or "")
        except Exception:
            return ""

    def text_content(self, *, timeout: Optional[int] = None) -> Optional[str]:
        del timeout
        el = self._first_element()
        if el is None:
            return None
        try:
            val = el.text_content()
            return str(val) if val is not None else None
        except Exception:
            return None

    def input_value(self, *, timeout: Optional[int] = None) -> str:
        del timeout
        el = self._first_element()
        if el is None:
            return ""
        try:
            return str(el.input_value() or "")
        except Exception:
            return ""

    def get_attribute(self, name: str, *, timeout: Optional[int] = None) -> Optional[str]:
        del timeout
        el = self._first_element()
        if el is None:
            return None
        try:
            return el.get_attribute(name)
        except Exception:
            return None


class ReadOnlyDriverPageView:
    """Playwright-compatible strictly read-only ``Page`` view over any ``BrowserDriver``."""

    def __init__(self, driver: BrowserDriver) -> None:
        self._driver = driver

    @property
    def url(self) -> str:
        return self._driver.url

    def title(self) -> str:
        return self._driver.title()

    def locator(self, selector: str) -> _ReadOnlyElementLocatorShim:
        return _ReadOnlyElementLocatorShim(lambda: self._driver.query_all(selector))


# ---------------------------------------------------------------------------
# Playwright sync Page driver
# ---------------------------------------------------------------------------


class PlaywrightElement:
    """``BrowserElement`` wrapper around a Playwright sync ``Locator``."""

    def __init__(self, locator: Any) -> None:
        self._locator = locator
        self._pinned = False
        self._proof: list[Any] = []
        self._point: Optional[tuple[int, int]] = None

    def is_visible(self) -> bool:
        try:
            return bool(self._locator.is_visible())
        except Exception:
            return False

    def is_enabled(self) -> bool:
        try:
            aria = self.get_attribute("aria-disabled")
            if aria is not None and aria.strip().lower() == "true":
                return False
            if self.get_attribute("disabled") is not None:
                return False
            return bool(self._locator.is_enabled())
        except Exception:
            return False

    def inner_text(self) -> str:
        try:
            txt = self._locator.inner_text(timeout=2000)
            return str(txt) if txt is not None else ""
        except Exception:
            tc = self.text_content()
            return tc if tc is not None else ""

    def text_content(self) -> Optional[str]:
        try:
            txt = self._locator.text_content(timeout=2000)
            return str(txt) if txt is not None else None
        except Exception:
            return None

    def input_value(self) -> str:
        try:
            if self._point is None:
                val = self._locator.evaluate(_READ_FIELD, timeout=2000)
            elif self._proof:
                val = self._command(self._proof[-1], "read")
            else:
                return ""
            return val if isinstance(val, str) else ""
        except Exception:
            return ""
        finally:
            self._release_proof()

    def get_attribute(self, name: str) -> Optional[str]:
        try:
            val = self._locator.get_attribute(name, timeout=2000)
            return str(val) if val is not None else None
        except Exception:
            return None

    def outer_html(self) -> str:
        try:
            raw = self._locator.evaluate("el => el.outerHTML", timeout=2000)
            return str(raw or "")
        except Exception:
            return ""

    def bounding_box(self) -> Optional[BoundingBox]:
        try:
            raw = self._locator.bounding_box() if self._pinned else self._locator.bounding_box(timeout=2000)
        except Exception:
            return None
        if not isinstance(raw, Mapping):
            return None
        try:
            return BoundingBox(
                x=float(raw["x"]),
                y=float(raw["y"]),
                width=float(raw["width"]),
                height=float(raw["height"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def scroll_into_view(self) -> None:
        try:
            self._locator.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass

    def _hit_result(self, cx: int, cy: int, *, timeout_ms: int = 5000) -> dict[str, Any]:
        try:
            if self._pinned:
                # The frame override has already checked ancestors and localized the point.
                # All results are truthy objects, including misses: no polling or retarget.
                frame = self._locator.owner_frame()
                probe = frame.wait_for_function(
                    "([el, pt]) => (" + _HIT_TEST_JS + ")(el, pt)",
                    arg=[self._locator, [cx, cy]], timeout=timeout_ms,
                )
                try:
                    res = probe.json_value()
                finally:
                    probe.dispose()
            else:
                res = self._locator.evaluate(_HIT_TEST_JS, [cx, cy], timeout=timeout_ms)
        except Exception:
            return {"ok": False, "reason": "hit-error"}
        if not isinstance(res, Mapping):
            return {"ok": False, "reason": "hit-error"}
        return dict(res)

    @staticmethod
    def _raise_intercepted(message: str, result: Mapping[str, Any], cx: int, cy: int) -> None:
        def _mk(key: str) -> Optional[dict[str, Any]]:
            v = result.get(key)
            return dict(v) if isinstance(v, Mapping) else None

        raise ElementClickInterceptedError(
            f"{message} at center ({cx},{cy}): {result.get('reason') or 'occluded'}",
            reason=str(result.get("reason") or "occluded"),
            cx=cx,
            cy=cy,
            occluder=_mk("occluder"),
            portal=_mk("portal"),
            close=_mk("close"),
        )

    def _center_xy(self) -> tuple[int, int]:
        box = self.bounding_box()
        if box is None or not box.is_valid:
            raise ElementClickInterceptedError(
                "Element has no valid visible bounding box (detached, hidden, or zero-size)",
                reason="no-box",
            )
        return box.center_xy

    @contextmanager
    def _pin(self, timeout_ms: int):
        resolve = getattr(self._locator, "element_handle", None)
        handle = None
        try:
            if not callable(resolve):  # Scoped wrappers such as Fortuna's _CloseHandle.
                yield self
                return
            handle = resolve(timeout=timeout_ms)
            if handle is None:
                raise BrowserDriverError("Click target unavailable")
            target = copy(self)  # Keep polymorphic frame/ancestor hit checks.
            target._locator = handle
            target._pinned = True
            yield target
        except BrowserDriverError:
            raise
        except Exception:
            raise BrowserDriverError("Target check failed") from None
        finally:
            if handle is not None:
                with suppress(Exception):
                    handle.dispose()

    @staticmethod
    def _command(proof, op):
        return proof.evaluate("(fence, op) => fence(op)", op)

    def _release_proof(self) -> bool:
        ok = True
        while self._proof:
            proof = self._proof.pop()
            try:
                if self._command(proof, "stop") is not True:
                    ok = False
            except Exception:
                ok = False
            finally:
                with suppress(Exception):
                    proof.dispose()
        return ok

    def dispose_hit_proof(self) -> None:
        """End an abandoned gesture; retain the original point to forbid rebinding."""
        self._release_proof()

    def _snapshot(self, target, cx: int, cy: int) -> None:
        frame = target._locator.owner_frame()
        chain = []
        while frame.parent_frame:
            chain.append(frame)
            frame = frame.parent_frame
        for child in reversed(chain):
            owner = child.frame_element()
            try:
                proof = owner.evaluate_handle(_FENCE_JS, [cx, cy, True])
                self._proof.append(proof)
                offset = self._command(proof, "offset")
                cx, cy = offset["x"], offset["y"]
            finally:
                owner.dispose()
        self._proof.append(target._locator.evaluate_handle(_FENCE_JS, [cx, cy, False]))

    def _verify(self, target, timeout_ms: int) -> tuple[int, int]:
        target.scroll_into_view()
        cx, cy = target._center_xy()
        result = target._hit_result(cx, cy, timeout_ms=timeout_ms)
        if not result.get("ok"):
            self._raise_intercepted("Hit-target validation failed", result, cx, cy)
        if self._point is None:
            self._point = (cx, cy)
            self._snapshot(target, cx, cy)
        options = {} if target._pinned else {"timeout": timeout_ms}
        if (self._point != (cx, cy) or not self._proof
                or target._locator.evaluate("(el, fence) => fence('same', el)", self._proof[-1], **options) is not True
                or any(self._command(p, "check") is not True for p in self._proof[:-1])):
            raise ElementClickInterceptedError("Click target changed", reason="target-changed", cx=cx, cy=cy)
        return cx, cy

    def assert_hit_target(self) -> None:
        if not self.is_visible():
            raise ElementClickInterceptedError("Element is not visible", reason="invisible")
        try:
            with self._pin(5000) as target:
                self._verify(target, 5000)
        except Exception:
            self._release_proof()
            raise

    def _hover_failure(self, cx: int, cy: int, timeout_ms: int) -> BrowserDriverError:
        # Diagnostic only: a hover timeout must not become a certified intercept.
        error = BrowserDriverError("Hover failed before click")
        if self._pinned:
            with suppress(Exception):
                result = self._hit_result(cx, cy, timeout_ms=max(1, min(timeout_ms, 250)))
                if result.get("ok") is False and result.get("reason") == "occluded" and result.get("occluder"):
                    error.detail = {"cx": cx, "cy": cy, **{k: result.get(k) for k in (
                        "reason", "occluder", "portal", "close")}}
        return error

    def bind_storno_deadline(self, deadline: float, remaining_ms: int) -> bool:
        return bool(self._proof) and self._command(
            self._proof[-1], {"stornoUntil": deadline, "remainingMs": remaining_ms}) is True

    def click(self, *, timeout_ms: int = 5000) -> None:
        wait = max(1, min(int(timeout_ms), 5000))
        try:
            with self._pin(wait) as target:
                cx, cy = self._verify(target, wait)
                try:
                    target._locator.hover(timeout=wait)
                except Exception:
                    raise target._hover_failure(cx, cy, wait) from None
                box = target.bounding_box()
                if not box or box.center_xy != (cx, cy):
                    raise ElementClickInterceptedError("Center moved", reason="moved-or-clipped", cx=cx, cy=cy)
                result = target._hit_result(cx, cy, timeout_ms=wait)
                if not result.get("ok"):
                    self._raise_intercepted("Hit-target revalidation after hover failed", result, cx, cy)
                for proof in self._proof:
                    border = self._command(proof, "arm")
                    if not border:
                        raise ElementClickInterceptedError("Click target changed", reason="target-changed", cx=cx, cy=cy)
                try:
                    # Playwright adds the global box and border, not the frame-local rect.
                    position = {"x": cx - box.x - border["x"], "y": cy - box.y - border["y"]}
                    target._locator.click(position=position, timeout=wait)
                    if not self._release_proof():
                        raise BrowserDriverError("Unverified delivery")
                except Exception:
                    raise BrowserDriverError("Click delivery uncertain") from None
        finally:
            self._release_proof()

    def _require_field(self, op: str) -> None:
        if not self._proof or any(self._command(p, op) is not True for p in self._proof):
            raise BrowserDriverError("Original field unavailable")

    def fill(self, value: str, *, timeout_ms: int = 5000) -> None:
        wait = max(1, min(int(timeout_ms), 5000))
        focus_started = False
        try:
            with self._pin(wait) as target:
                self._verify(target, wait)
                self._require_field("field")
                focus_started = True
                target._locator.focus()
                self._verify(target, wait)
                self._require_field("edit")
                # Locator.fill and ElementHandle.fill may refocus after a redirect.
                keyboard = target._locator.owner_frame().page.keyboard
                keyboard.press("ControlOrMeta+a")
                self._require_field("selected")
                if value:
                    keyboard.insert_text(str(value))
                else:
                    keyboard.press("Backspace")
                self._require_field("finish")
        except Exception as exc:
            self._release_proof()
            if not focus_started and isinstance(exc, ElementClickInterceptedError):
                raise
            raise BrowserDriverError("Field delivery uncertain") from None

    def query_all(self, selector: str) -> list[BrowserElement]:
        try:
            sub = self._locator.locator(selector)
            cnt = int(sub.count())
            return [PlaywrightElement(sub.nth(i)) for i in range(cnt)]
        except Exception:
            return []


class PlaywrightPageDriver:
    """``BrowserDriver`` wrapper around a Playwright sync ``Page``."""

    def __init__(self, page: Any) -> None:
        self._page = page

    @property
    def raw_page(self) -> Any:
        return self._page

    @contextmanager
    def refund_banner_frame(self):
        """A temporary DOM/CSS-only view of this page, with no navigation or input."""
        from ..journal import StornoConfirmationError
        from ..readers.cdp import ALLOWED_READONLY_CDP_METHODS, CdpProtocolError, ReadOnlyCdpFrame

        try:
            session = self._page.context.new_cdp_session(self._page)
        except Exception:
            raise StornoConfirmationError("refund_conflict") from None

        class Client:
            def send(self, method, params=None, **_):
                if method not in ALLOWED_READONLY_CDP_METHODS or not method.startswith(("DOM.", "CSS.")):
                    raise StornoConfirmationError("refund_conflict")
                try:
                    return session.send(method, params or {})
                except Exception as exc:
                    if (method == "DOM.getBoxModel" and getattr(exc, "message", "") ==
                            "CDPSession.send: Protocol error (DOM.getBoxModel): Could not compute box model."):
                        raise CdpProtocolError("CDP DOM.getBoxModel error: Could not compute box model.") from None
                    raise StornoConfirmationError("refund_conflict") from None

        try:
            client = Client()
            client.send("DOM.enable")
            client.send("CSS.enable")
            document = client.send("DOM.getDocument", {"depth": 0, "pierce": False})
            root = document.get("root") if isinstance(document, Mapping) else None
            if (not isinstance(root, Mapping) or root.get("nodeType") != 9
                    or type(root.get("nodeId")) is not int or root["nodeId"] <= 0):
                raise StornoConfirmationError("refund_conflict")
            yield ReadOnlyCdpFrame(client, session_id="", url="", root_node_id=root["nodeId"])
        finally:
            try:
                session.detach()
            except Exception:
                raise StornoConfirmationError("refund_conflict") from None

    @property
    def url(self) -> str:
        try:
            return str(getattr(self._page, "url", "") or "")
        except Exception:
            return ""

    def title(self) -> str:
        try:
            return str(self._page.title() or "")
        except Exception:
            return ""

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        safe_url = assert_safe_http_url(url)
        try:
            resp = self._page.goto(safe_url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            return NavigationResponse(
                url=self.url or safe_url,
                status=None,
                headers={},
                redirect_chain=(),
                content_type="",
                error_text=sanitize_text(str(exc)),
            )
        if resp is None:
            return NavigationResponse(url=self.url or safe_url)

        status_val = getattr(resp, "status", None)
        status = int(status_val) if isinstance(status_val, int) and not isinstance(status_val, bool) else None
        raw_headers = getattr(resp, "headers", None)
        if callable(raw_headers):
            try:
                raw_headers = raw_headers()
            except Exception:
                raw_headers = {}
        headers: dict[str, str] = {}
        if isinstance(raw_headers, Mapping):
            headers = {str(k).strip().lower(): str(v).strip() for k, v in raw_headers.items()}

        redirect_chain: list[dict[str, Any]] = []
        req = getattr(resp, "request", None)
        if req is not None:
            prev = getattr(req, "redirected_from", None)
            depth = 0
            while prev is not None and depth < 10:
                prev_url = str(getattr(prev, "url", "") or "")
                prev_status = None
                try:
                    prev_resp = prev.response() if callable(getattr(prev, "response", None)) else None
                    prev_status = getattr(prev_resp, "status", None) if prev_resp is not None else None
                except Exception:
                    prev_status = None
                redirect_chain.append({"url": prev_url, "status": prev_status})
                prev = getattr(prev, "redirected_from", None)
                depth += 1
            redirect_chain.reverse()

        final_url = str(getattr(resp, "url", None) or self.url or safe_url)
        return NavigationResponse(
            url=final_url,
            status=status,
            headers=headers,
            redirect_chain=tuple(redirect_chain),
            content_type=headers.get("content-type", ""),
            error_text="",
        )

    def query_all(self, selector: str) -> list[BrowserElement]:
        try:
            loc = self._page.locator(selector)
            cnt = int(loc.count())
            return [PlaywrightElement(loc.nth(i)) for i in range(cnt)]
        except Exception:
            return []

    def screenshot(self, *, full_page: bool = False) -> bytes:
        data = self._page.screenshot(type="png", full_page=full_page)
        return bytes(data)

    def outer_html(self, selector: Optional[str] = None) -> str:
        if selector:
            els = self.query_all(selector)
            if els:
                return els[0].outer_html()
            return ""
        try:
            return str(self._page.content() or "")
        except Exception:
            return ""

    def wait_ms(self, ms: int) -> None:
        if ms <= 0:
            return
        wait_fn = getattr(self._page, "wait_for_timeout", None)
        if callable(wait_fn):
            wait_fn(int(ms))
        else:
            time.sleep(float(ms) / 1000.0)

    def park_blank(self, *, timeout_ms: int = 5000) -> str:
        """Park the active tab on ``about:blank`` so idle CPU/JS polling drops to ~0."""
        try:
            self._page.goto("about:blank", wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception:
            pass
        return self.url or "about:blank"

    def readonly_page_view(self) -> Any:
        return self._page


# ---------------------------------------------------------------------------
# Pure-stdlib Active CDP driver (completely separate from readers/cdp.py)
# ---------------------------------------------------------------------------

_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
        "fieldset", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
        "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
        "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
    }
)
_IGNORED_TEXT_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "template"})


class _MinimalHtmlTextExtractor(html.parser.HTMLParser):
    def __init__(self, *, preserve_newlines: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self._preserve_newlines = preserve_newlines
        self._ignore_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _IGNORED_TEXT_TAGS:
            self._ignore_depth += 1
        elif self._preserve_newlines and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _IGNORED_TEXT_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
        elif self._preserve_newlines and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignore_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        if not self._preserve_newlines:
            return raw
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        return "\n".join(lines)


def _html_to_text(outer_html: str, *, inner_mode: bool = True) -> str:
    parser = _MinimalHtmlTextExtractor(preserve_newlines=inner_mode)
    parser.feed(outer_html)
    parser.close()
    return parser.get_text()


class _LoopbackWebSocket:
    """Minimal loopback-only RFC 6455 WebSocket for active CDP execution."""

    def __init__(self, ws_url: str, *, timeout: float = 15.0) -> None:
        parsed = urlsplit(ws_url)
        if parsed.scheme != "ws":
            raise BrowserDriverError(f"Only ws:// loopback CDP URLs are supported, got {parsed.scheme!r}")
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise BrowserDriverError(f"Refusing non-loopback CDP WebSocket host: {host!r}")
        port = parsed.port or 80
        if port in RESERVED_CDP_PORTS:
            raise BrowserDriverError(f"Refusing reserved production CDP port {port}")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False
        self._handshake(host, port, path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key_str = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key_str}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserDriverError("CDP WebSocket closed during handshake")
            self._buf.extend(chunk)
            if len(self._buf) > 65536:
                raise BrowserDriverError("CDP WebSocket handshake header too large")

        head_end = self._buf.index(b"\r\n\r\n")
        head_raw = bytes(self._buf[:head_end]).decode("latin-1")
        del self._buf[: head_end + 4]
        lines = head_raw.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise BrowserDriverError("CDP WebSocket handshake rejected")
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                hdrs[k.strip().lower()] = v.strip()
        expected = base64.b64encode(
            hashlib.sha1((key_str + _WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if hdrs.get("sec-websocket-accept") != expected:
            raise BrowserDriverError("CDP WebSocket Sec-WebSocket-Accept mismatch")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise BrowserDriverError("CDP WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise BrowserDriverError("CDP WebSocket is closed")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, *, timeout: Optional[float] = None) -> str:
        if timeout is not None:
            self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        while True:
            first2 = self._recv_exact(2)
            fin = bool(first2[0] & 0x80)
            opcode = first2[0] & 0x0F
            masked = bool(first2[1] & 0x80)
            length = first2[1] & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                self._closed = True
                raise BrowserDriverError("CDP WebSocket closed by browser")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
        try:
            self._sock.close()
        except Exception:
            pass


_GAMING_LIMIT_RE = re.compile(r"limit|prest[aá]vk|zodpovedn|vyl[uú]č|[uú]rhh", re.IGNORECASE)


class ActiveCdpClient:
    """Loopback-only active CDP JSON-RPC transport (separate from read-only readers)."""

    # A logout alert() raised after load blocks every later reply. Opt-in, for the relogin helper only.
    expiry_alerts_to_close: int = 0
    _broken_method: str = ""
    _broken_elapsed_ms: int = 0
    # Sees every event as it arrives; the event list itself stays with its readers.
    observer: Optional[Callable[[Mapping[str, Any]], None]] = None
    _unawaited: Optional[dict[int, Optional[dict[str, Any]]]] = None

    def __init__(self, ws_url: str, *, timeout: float = 15.0) -> None:
        self._ws = _LoopbackWebSocket(ws_url, timeout=timeout)
        self._next_id = 1
        self._events: list[dict[str, Any]] = []
        self._default_timeout = timeout
        self._broken: bool = False
        self._broken_method: str = ""
        self._broken_elapsed_ms: int = 0

    @property
    def is_broken(self) -> bool:
        return self._broken

    def _break_transport(self, method: str, started: float) -> None:
        """Latch the transport broken, keeping only the first timed-out method and elapsed ms."""
        if not self._broken:
            self._broken_method = str(method)
            self._broken_elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        self._broken = True
        with suppress(Exception):
            self._ws.close()

    def _prior_timeout_error(self) -> CdpConnectionLostError:
        return CdpConnectionLostError(
            "CDP WebSocket closed after prior timeout",
            method=self._broken_method,
            elapsed_ms=self._broken_elapsed_ms,
        )

    def send(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        session_id: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        if self._broken:
            raise self._prior_timeout_error()
        if method == "Page.navigate":
            nav_url = params.get("url") if isinstance(params, Mapping) else None
            assert_safe_http_url(nav_url)
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = dict(params)
        if session_id:
            payload["sessionId"] = session_id
        self._ws.send_text(json.dumps(payload))
        started = time.monotonic()
        deadline = started + (timeout if timeout is not None else self._default_timeout)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._break_transport(method, started)
                raise CdpCommandTimeoutError(
                    f"Active CDP command {method!r} timed out",
                    method=method,
                    elapsed_ms=self._broken_elapsed_ms,
                )
            try:
                raw = self._ws.recv_text(timeout=rem)
            except (socket.timeout, TimeoutError) as exc:
                self._break_transport(method, started)
                raise CdpCommandTimeoutError(
                    f"Active CDP command {method!r} timed out",
                    method=method,
                    elapsed_ms=self._broken_elapsed_ms,
                ) from exc
            msg = json.loads(raw)
            if "id" not in msg:
                self._on_event(msg)
                self._close_expiry_alert(msg)
                continue
            if msg.get("id") != req_id:
                self._keep_unawaited(msg)
                continue
            if "error" in msg:
                err = msg["error"]
                raise BrowserDriverError(f"CDP {method} error: {err.get('message', err)}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}

    def _on_event(self, msg: dict[str, Any]) -> None:
        self._events.append(msg)
        if self.observer is not None:
            with suppress(Exception):
                self.observer(msg)

    def post_unawaited(self, method: str, params: Mapping[str, Any], *, session_id: Optional[str] = None) -> int:
        """Send a read-only command nobody waits for: a missing reply can never break the transport."""
        if method != "Network.getResponseBody":
            raise ValueError(f"post_unawaited does not allow {method!r}")
        if self._broken:
            raise self._prior_timeout_error()
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": req_id, "method": method, "params": dict(params)}
        if session_id:
            payload["sessionId"] = session_id
        self._ws.send_text(json.dumps(payload))
        self._unawaited = {**(self._unawaited or {}), req_id: None}
        return req_id

    def _keep_unawaited(self, msg: Mapping[str, Any]) -> None:
        if self._unawaited and msg.get("id") in self._unawaited:
            self._unawaited[msg["id"]] = msg.get("result") if isinstance(msg.get("result"), dict) else {}

    def unawaited_reply(self, req_id: int) -> Optional[dict[str, Any]]:
        """``None`` while nothing came back, ``{}`` after an error."""
        return (self._unawaited or {}).get(req_id)

    def stop_observing(self) -> None:
        self.observer = self._unawaited = None

    def _close_expiry_alert(self, event: Mapping[str, Any]) -> None:
        """Close a plain session-expiry alert. Any other dialog keeps blocking and fails closed."""
        params = event.get("params") or {}
        if (self.expiry_alerts_to_close <= 0 or event.get("method") != "Page.javascriptDialogOpening"
                or params.get("type") != "alert" or not _LOGGED_OUT_JS_DIALOG_RE.search(str(params.get("message") or ""))
                # A gaming limit or break may also mention logout. Never close it, never log in after it.
                or _GAMING_LIMIT_RE.search(str(params.get("message") or ""))):
            return
        self.expiry_alerts_to_close -= 1
        reply: dict[str, Any] = {"id": self._next_id, "method": "Page.handleJavaScriptDialog", "params": {"accept": False}}
        self._next_id += 1
        if event.get("sessionId"):
            reply["sessionId"] = event["sessionId"]
        self._ws.send_text(json.dumps(reply))

    def navigate_blank(
        self,
        *,
        session_id: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """Park a CDP page session on hardcoded ``about:blank`` (zero caller-controlled URL)."""
        if self._broken:
            raise self._prior_timeout_error()
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {
            "id": req_id,
            "method": "Page.navigate",
            "params": {"url": "about:blank"},
        }
        if session_id:
            payload["sessionId"] = session_id
        self._ws.send_text(json.dumps(payload))
        started = time.monotonic()
        deadline = started + (timeout if timeout is not None else self._default_timeout)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._break_transport("Page.navigate", started)
                raise CdpCommandTimeoutError(
                    "Active CDP command 'Page.navigate' (about:blank) timed out",
                    method="Page.navigate",
                    elapsed_ms=self._broken_elapsed_ms,
                )
            try:
                raw = self._ws.recv_text(timeout=rem)
            except (socket.timeout, TimeoutError) as exc:
                self._break_transport("Page.navigate", started)
                raise CdpCommandTimeoutError(
                    "Active CDP command 'Page.navigate' (about:blank) timed out",
                    method="Page.navigate",
                    elapsed_ms=self._broken_elapsed_ms,
                ) from exc
            msg = json.loads(raw)
            if "id" not in msg:
                self._on_event(msg)
                continue
            if msg.get("id") != req_id:
                self._keep_unawaited(msg)
                continue
            if "error" in msg:
                err = msg["error"]
                raise BrowserDriverError(f"CDP Page.navigate(about:blank) error: {err.get('message', err)}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}

    def pump_events(self, *, duration: float = 0.1) -> list[dict[str, Any]]:
        if self._broken:
            return self.drain_events()
        deadline = time.monotonic() + max(0.0, duration)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                raw = self._ws.recv_text(timeout=rem)
            except (socket.timeout, TimeoutError, BrowserDriverError):
                break
            msg = json.loads(raw)
            if "id" not in msg:
                self._on_event(msg)
            else:
                self._keep_unawaited(msg)
        out = list(self._events)
        self._events.clear()
        return out

    def drain_events(self) -> list[dict[str, Any]]:
        out = list(self._events)
        self._events.clear()
        return out

    def close(self) -> None:
        self._ws.close()


class ActiveCdpElement:
    """``BrowserElement`` backed by active CDP DOM/Input commands."""

    def __init__(self, driver: ActiveCdpPageDriver, node_id: int) -> None:
        self._driver = driver
        self._document = driver._document
        self._id = node_id
        self._proof: Optional[str] = None
        self._point: Optional[tuple[int, int]] = None

    @property
    def _node_id(self) -> int:
        # Blink reuses numeric node IDs after a reload, even for unrelated elements.
        if self._document is not self._driver._document:
            raise BrowserDriverError("Element belongs to a previous document")
        return self._id

    def session_identity(self):
        return self._document, self._node_id

    def session_attributes(self):
        result = self._driver._send("DOM.getAttributes", {"nodeId": self._node_id})
        return cdp_session_attributes(result["attributes"])

    def session_nodes(self, selector: str):
        result = self._driver._send("DOM.querySelectorAll", {"nodeId": self._node_id, "selector": selector})
        return _session_elements(self._driver, result)

    def _call_on_remote(self, function_declaration: str, arguments: Optional[list[dict[str, Any]]] = None,
                        *, handle: bool = False) -> Any:
        """DOM.resolveNode -> Runtime.callFunctionOn, always Runtime.releaseObject."""
        res = self._driver._send("DOM.resolveNode", {"nodeId": self._node_id})
        obj = res.get("object")
        if not isinstance(obj, Mapping) or not obj.get("objectId"):
            raise BrowserDriverError("DOM.resolveNode failed: node detached or unknown")
        object_id = str(obj["objectId"])
        try:
            params: dict[str, Any] = {
                "objectId": object_id,
                "functionDeclaration": function_declaration,
                "returnByValue": not handle,
            }
            if arguments is not None:
                params["arguments"] = arguments
            called = self._driver._send("Runtime.callFunctionOn", params)
            result = called.get("result") or {}
            if called.get("exceptionDetails"):
                raise BrowserDriverError("Remote element check failed")
            return result.get("objectId" if handle else "value")
        finally:
            try:
                self._driver._send("Runtime.releaseObject", {"objectId": object_id})
            except Exception:
                pass

    def _hit_result(self, cx: int, cy: int) -> dict[str, Any]:
        try:
            value = self._call_on_remote(_CDP_HIT_TEST, [{"value": [cx, cy]}])
        except Exception:
            return {"ok": False, "reason": "hit-error"}
        if not isinstance(value, Mapping):
            return {"ok": False, "reason": "hit-error"}
        return dict(value)

    @staticmethod
    def _raise_intercepted(message: str, result: Mapping[str, Any], cx: int, cy: int) -> None:
        def _mk(key: str) -> Optional[dict[str, Any]]:
            v = result.get(key)
            return dict(v) if isinstance(v, Mapping) else None

        raise ElementClickInterceptedError(
            f"{message} at center ({cx},{cy}): {result.get('reason') or 'occluded'}",
            reason=str(result.get("reason") or "occluded"),
            cx=cx,
            cy=cy,
            occluder=_mk("occluder"),
            portal=_mk("portal"),
            close=_mk("close"),
        )

    def get_attribute(self, name: str) -> Optional[str]:
        try:
            res = self._driver._send("DOM.getAttributes", {"nodeId": self._node_id})
        except BrowserDriverError:
            return None
        attrs = res.get("attributes") or ()
        target = name.lower()
        for i in range(0, len(attrs) - 1, 2):
            if str(attrs[i]).lower() == target:
                return str(attrs[i + 1])
        return None

    def outer_html(self) -> str:
        try:
            res = self._driver._send("DOM.getOuterHTML", {"nodeId": self._node_id})
            return str(res.get("outerHTML") or "")
        except BrowserDriverError:
            return ""

    def inner_text(self) -> str:
        text = self._call_on_remote("function(){return this.innerText ?? this.textContent}")
        return text if isinstance(text, str) else ""

    def text_content(self) -> Optional[str]:
        raw = self.outer_html()
        return _html_to_text(raw, inner_mode=False) if raw else None

    def input_value(self) -> str:
        try:
            value = self._call_on_remote(_CDP_READ_FIELD) if self._point is None else self._command("read")
            return value if isinstance(value, str) else ""
        except Exception:
            return ""
        finally:
            self._release_proof()

    def is_enabled(self) -> bool:
        if self.get_attribute("disabled") is not None:
            return False
        aria = self.get_attribute("aria-disabled")
        if aria is not None and aria.strip().lower() == "true":
            return False
        return True

    def bounding_box(self) -> Optional[BoundingBox]:
        try:
            res = self._driver._send("DOM.getBoxModel", {"nodeId": self._node_id})
            model = res.get("model") or {}
            quad = model.get("border") or model.get("content")
            if isinstance(quad, Sequence) and len(quad) >= 8:
                xs = [float(quad[i]) for i in (0, 2, 4, 6)]
                ys = [float(quad[i]) for i in (1, 3, 5, 7)]
                min_x, max_x = min(xs), max(xs)
                min_y, max_y = min(ys), max(ys)
                return BoundingBox(x=min_x, y=min_y, width=max_x - min_x, height=max_y - min_y)
        except (BrowserDriverError, ValueError, TypeError):
            return None
        return None

    def is_visible(self) -> bool:
        if self.get_attribute("hidden") is not None:
            return False
        try:
            style_res = self._driver._send("CSS.getComputedStyleForNode", {"nodeId": self._node_id})
            styles = {
                str(e.get("name", "")).lower(): str(e.get("value", "")).strip().lower()
                for e in (style_res.get("computedStyle") or ())
                if isinstance(e, Mapping)
            }
            if styles.get("display") == "none":
                return False
            if styles.get("visibility") in ("hidden", "collapse"):
                return False
            if styles.get("opacity") == "0":
                return False
        except BrowserDriverError:
            pass
        box = self.bounding_box()
        return bool(box is not None and box.is_valid)

    def scroll_into_view(self) -> None:
        try:
            self._driver._send("DOM.scrollIntoViewIfNeeded", {"nodeId": self._node_id})
        except BrowserDriverError:
            pass

    def _center_xy(self) -> tuple[int, int]:
        box = self.bounding_box()
        if box is None or not box.is_valid:
            raise ElementClickInterceptedError(
                "Element has no valid visible bounding box (detached, hidden, or zero-size)",
                reason="no-box",
            )
        return box.center_xy

    def _validate_hit(self) -> tuple[int, int]:
        self.scroll_into_view()
        if not self.is_visible():
            raise ElementClickInterceptedError("Element is not visible", reason="invisible")
        cx, cy = self._center_xy()
        result = self._hit_result(cx, cy)
        if not result.get("ok"):
            self._raise_intercepted("Hit-target validation failed", result, cx, cy)
        return cx, cy

    def bind_wager(self, wrapper, leg, stake, stake_cents, deadline) -> bool:
        if not self._proof:
            return False
        for command, node in (({'bindSlip': deadline}, wrapper), ('inSlip', leg), ({'stakeCents': stake_cents}, stake)):
            if not isinstance(node, ActiveCdpElement) or node._driver is not self._driver:
                return False
            if node._call_on_remote('function(proof,op){return proof(op,this)}',
                                    [{'objectId': self._proof}, {'value': command}]) is not True:
                return False
        self._wager_deadline = deadline
        return True

    def bind_storno_deadline(self, deadline: float, remaining_ms: int) -> bool:
        return self._command({"stornoUntil": deadline, "remainingMs": remaining_ms}) is True

    def _command(self, op: str | dict):
        if not self._proof:
            raise BrowserDriverError("No target proof")
        response = self._driver._send("Runtime.callFunctionOn", {
            "objectId": self._proof, "functionDeclaration": "function(op){return this(op)}",
            "arguments": [{"value": op}], "returnByValue": True,
        })
        if response.get("exceptionDetails"):
            raise BrowserDriverError("Target check failed")
        return response["result"].get("value")

    def _release_proof(self) -> bool:
        if not self._proof:
            return False
        try:
            return self._command("stop") is True
        except Exception:
            return False
        finally:
            with suppress(Exception):
                self._driver._send("Runtime.releaseObject", {"objectId": self._proof})
            self._proof = None

    def dispose_hit_proof(self) -> None:
        """End an abandoned gesture; retain the original point to forbid rebinding."""
        self._release_proof()

    def assert_hit_target(self) -> None:
        try:
            cx, cy = self._validate_hit()
            if self._point is None:
                self._point = (cx, cy)
                self._proof = self._call_on_remote(
                    "function(pt){return (" + _FENCE_JS + ")(this, pt)}",
                    [{"value": [cx, cy, False]}], handle=True)
            if self._point != (cx, cy) or self._command("check") is not True:
                raise ElementClickInterceptedError("Click target changed", reason="target-changed", cx=cx, cy=cy)
        except BrowserDriverError:
            self._release_proof()
            raise
        except Exception:
            self._release_proof()
            raise BrowserDriverError("Target check failed") from None

    def click(self, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.assert_hit_target()
        try:
            self._dispatch_click()
        finally:
            self._release_proof()

    def _dispatch_click(self) -> None:
        try:
            cx, cy = self._point
            send = self._driver._send
            method = "Input.dispatchMouseEvent"
            send(method, {"type": "mouseMoved", "x": cx, "y": cy})
            result = self._hit_result(cx, cy)
            if not result.get("ok"):
                self._raise_intercepted("Hit-target revalidation after hover failed", result, cx, cy)
            if self._center_xy() != (cx, cy) or not self._command("arm"):
                raise ElementClickInterceptedError("Click target changed", reason="target-changed", cx=cx, cy=cy)
            # Hover and fence commands can receive late denials or SPA navigations.
            guard = getattr(self._driver, "_input_guard", None)
            if guard is not None and not guard():
                self._command("cancel")
                raise BrowserDriverError("Page changed or access denied before press")
            # The page fence validates the exact target again on each trusted event.
            # Keep all CDP reads before the final synchronous publication proof.
            args = {"x": cx, "y": cy, "button": "left", "clickCount": 1}
            pressed = {"type": "mousePressed", **args}
            trace = getattr(self, 'submit_trace', None)
            bound = getattr(self, "_wager_deadline", None)
            if trace is not None or bound is not None:
                allowed = False
                if (trace is None or trace.contract is None or type(bound) not in (int, float)
                        or bound != trace.contract.press_deadline_at):
                    if trace is not None:
                        trace.deny("press_deadline_missing")
                elif trace.authorize():
                    # The proof can block on RPC/SQL. Re-read the current guard,
                    # then let before_press check STOP and sample both clocks last.
                    current = getattr(self._driver, "_input_guard", None)
                    try:
                        allowed = ((current is None and guard is None) or
                                   (current is not None and current() is True))
                    except Exception:
                        allowed = False
                    if not allowed:
                        trace.deny("press_stopped")
                    else:
                        allowed = trace.before_press()
                if not allowed:
                    self._command('cancel')
                    raise ElementClickInterceptedError('Submit proof expired', reason='proof-expired', cx=cx, cy=cy)
            try:
                try:
                    send(method, pressed)
                except Exception:
                    with suppress(Exception):
                        self._command("cancel")
                    raise
                finally:
                    send(method, {"type": "mouseReleased", **args})
                if self._command("stop") is not True:
                    raise BrowserDriverError("Unverified delivery")
            except Exception:
                raise BrowserDriverError("Click delivery uncertain") from None
        except BrowserDriverError:
            raise
        except Exception:
            raise BrowserDriverError("Click target check failed") from None

    def _require_field(self, op: str) -> None:
        if self._command(op) is not True:
            raise BrowserDriverError("Original field unavailable")

    def fill(self, value: str, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.assert_hit_target()
        try:
            self._require_field("field")
            self._dispatch_click()  # Converts every possible press failure to uncertainty.
        except Exception as exc:
            self._release_proof()
            if isinstance(exc, ElementClickInterceptedError):
                raise
            raise BrowserDriverError("Field delivery uncertain") from None
        try:
            self._require_field("edit")
            for key, code, modifiers in (("a", 65, 2), ("Backspace", 8, 0)):
                for kind in ("rawKeyDown", "keyUp"):
                    self._require_field("focused")
                    params = {"type": kind, "modifiers": modifiers, "windowsVirtualKeyCode": code, "key": key}
                    if key == "a" and kind == "rawKeyDown":
                        params["commands"] = ["selectAll"]  # Ctrl+A alone is not select-all on macOS.
                    self._driver._send("Input.dispatchKeyEvent", params)
                self._require_field("selected" if key == "a" else "empty")
            if value:
                self._driver._send("Input.insertText", {"text": str(value)})
            self._require_field("finish")
        except Exception:
            self._release_proof()
            raise BrowserDriverError("Field delivery uncertain") from None

    def query_all(self, selector: str) -> list[BrowserElement]:
        try:
            res = self._driver._send(
                "DOM.querySelectorAll",
                {"nodeId": self._node_id, "selector": selector},
            )
            return [
                ActiveCdpElement(self._driver, nid)
                for nid in (res.get("nodeIds") or ())
                if isinstance(nid, int) and nid > 0
            ]
        except BrowserDriverError:
            return []


def _session_elements(driver, result):
    """Unlike permissive UI lookups, an incomplete query cannot rule out conflicts."""
    ids = result["nodeIds"]
    if len(ids) > MAX_SESSION_NODES or any(type(n) is not int or n <= 0 for n in ids):
        raise BrowserDriverError("invalid session selection")
    return [ActiveCdpElement(driver, n) for n in ids]


class ActiveCdpPageDriver:
    """Pure-stdlib active CDP ``BrowserDriver`` over an already-attached page session."""

    def __init__(self, client: ActiveCdpClient, *, session_id: str, url: str = "about:blank") -> None:
        self._client = client
        self._session_id = session_id
        self._url = url
        self._document = object()
        self._cached_root_id: Optional[int] = None
        self._send("Page.enable")
        self._send("Network.enable")
        self._send("DOM.enable")
        self._send("CSS.enable")

    def _send(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        return self._client.send(method, params, session_id=self._session_id, timeout=timeout)

    def _invalidate_doc_cache(self) -> None:
        self._document = object()
        self._input_guard = None
        self._cached_root_id = None

    def _root_node_id(self) -> Optional[int]:
        if self._cached_root_id is not None:
            return self._cached_root_id
        try:
            # depth=0 returns the document root nodeId in ~1ms (vs ~1.5s for depth=-1 on large SPAs);
            # Blink executes DOM.querySelectorAll / DOM.getOuterHTML natively against root nodeId.
            res = self._send("DOM.getDocument", {"depth": 0, "pierce": False})
            root = res.get("root") or {}
            nid = root.get("nodeId")
            if isinstance(nid, int) and nid > 0:
                self._cached_root_id = nid
                return nid
        except BrowserDriverError:
            return None
        return None

    @property
    def url(self) -> str:
        try:
            tree = self._send("Page.getFrameTree")
            u = (tree.get("frameTree") or {}).get("frame", {}).get("url")
            if u:
                self._url = str(u)
        except BrowserDriverError:
            pass
        return self._url

    def title(self) -> str:
        els = self.query_all("title")
        return els[0].inner_text() if els else ""

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        safe_url = assert_safe_http_url(url)
        self._invalidate_doc_cache()
        self._client.drain_events()
        timeout_s = max(1.0, float(timeout_ms) / 1000.0)
        try:
            nav = self._send("Page.navigate", {"url": safe_url}, timeout=timeout_s)
        except Exception as exc:
            return NavigationResponse(url=self._url or safe_url, error_text=sanitize_text(str(exc)))
        err_text = str(nav.get("errorText") or "").strip()
        main_frame_id = str(nav.get("frameId") or "")
        if not main_frame_id and not err_text:
            try:
                tree = self._send("Page.getFrameTree")
                main_frame_id = str((tree.get("frameTree") or {}).get("frame", {}).get("id") or "")
            except BrowserDriverError:
                main_frame_id = ""
        deadline = time.monotonic() + timeout_s
        status: Optional[int] = None
        headers: dict[str, str] = {}
        redirect_chain: list[dict[str, Any]] = []
        loaded = False
        dialog_blocked = False
        logged_out_alert = False
        while time.monotonic() < deadline and not err_text:
            for ev in self._client.pump_events(duration=0.025):
                if ev.get("sessionId") and ev.get("sessionId") != self._session_id:
                    continue
                m = ev.get("method")
                p = ev.get("params") or {}
                if m == "Page.javascriptDialogOpening":
                    if str(p.get("type") or "") == "alert":
                        if _LOGGED_OUT_JS_DIALOG_RE.search(str(p.get("message") or "")):
                            logged_out_alert = True
                        try:
                            self._send("Page.handleJavaScriptDialog", {"accept": False}, timeout=3.0)
                        except BrowserDriverError:
                            pass
                        except Exception:
                            err_text = "javascript_dialog_blocking"
                            dialog_blocked = True
                            break
                    else:
                        err_text = "javascript_dialog_blocking"
                        dialog_blocked = True
                        break
                elif m == "Network.requestWillBeSent" and p.get("type") == "Document":
                    ev_frame_id = str(p.get("frameId") or "")
                    if main_frame_id and ev_frame_id and ev_frame_id != main_frame_id:
                        continue
                    redir = p.get("redirectResponse")
                    if isinstance(redir, Mapping):
                        rh = {str(k).lower(): str(v) for k, v in (redir.get("headers") or {}).items()}
                        redirect_chain.append(
                            {
                                "url": str(redir.get("url") or ""),
                                "status": redir.get("status"),
                                "location": rh.get("location", ""),
                            }
                        )
                elif m == "Network.responseReceived" and p.get("type") == "Document":
                    ev_frame_id = str(p.get("frameId") or "")
                    if main_frame_id and ev_frame_id and ev_frame_id != main_frame_id:
                        continue
                    resp = p.get("response") or {}
                    st = resp.get("status")
                    if isinstance(st, int):
                        status = st
                    headers = {str(k).lower(): str(v) for k, v in (resp.get("headers") or {}).items()}
                elif m in ("Page.loadEventFired", "Page.domContentEventFired"):
                    loaded = True
            if loaded or dialog_blocked:
                break
        self._invalidate_doc_cache()
        final_url = (self._url or safe_url) if dialog_blocked else (self.url or safe_url)
        return NavigationResponse(
            url=final_url,
            status=status,
            headers=headers,
            redirect_chain=tuple(redirect_chain),
            content_type=headers.get("content-type", ""),
            error_text=err_text,
            logged_out_alert=logged_out_alert,
        )

    def _read_document(self, method: str, **params: str) -> dict[str, Any]:
        # getDocument invalidates Blink's existing node IDs. Read the live root
        # until a navigation outside goto() invalidates it. Never replay input.
        cached = self._cached_root_id is not None
        root = self._root_node_id()
        if root is not None:
            try:
                return self._send(method, {"nodeId": root, **params})
            except BrowserDriverError as exc:
                if cached and "node with given id" in str(exc).lower():
                    self._invalidate_doc_cache()
                    return self._read_document(method, **params)
        return {}

    def session_nodes(self, selector: str):
        if type(self).query_all is not ActiveCdpPageDriver.query_all:
            return self.query_all(selector)
        return _session_elements(self, self._read_document("DOM.querySelectorAll", selector=selector))

    def query_all(self, selector: str) -> list[BrowserElement]:
        res = self._read_document("DOM.querySelectorAll", selector=selector)
        return [
            ActiveCdpElement(self, nid)
            for nid in (res.get("nodeIds") or ())
            if isinstance(nid, int) and nid > 0
        ]

    def screenshot(self, *, full_page: bool = False) -> bytes:
        params: dict[str, Any] = {"format": "png", "optimizeForSpeed": True}
        if full_page:
            params["captureBeyondViewport"] = True
        res = self._send("Page.captureScreenshot", params)
        return base64.b64decode(str(res.get("data") or ""))

    def outer_html(self, selector: Optional[str] = None) -> str:
        if selector:
            els = self.query_all(selector)
            return els[0].outer_html() if els else ""
        return str(self._read_document("DOM.getOuterHTML").get("outerHTML") or "")

    def wait_ms(self, ms: int) -> None:
        if ms > 0:
            time.sleep(float(ms) / 1000.0)

    def park_blank(self, *, timeout_ms: int = 5000) -> str:
        """Park the attached CDP page on ``about:blank`` to halt bookmaker JS/WS idle CPU."""
        self._invalidate_doc_cache()
        self._client.drain_events()
        timeout_s = max(1.0, float(timeout_ms) / 1000.0)
        self._client.navigate_blank(session_id=self._session_id, timeout=timeout_s)
        deadline = time.monotonic() + min(timeout_s, 3.0)
        while time.monotonic() < deadline:
            events = self._client.pump_events(duration=0.05)
            if any(
                (not ev.get("sessionId") or ev.get("sessionId") == self._session_id)
                and ev.get("method") in ("Page.loadEventFired", "Page.domContentEventFired", "Page.frameNavigated")
                for ev in events
            ):
                break
        self._invalidate_doc_cache()
        self._url = "about:blank"
        return self.url or "about:blank"

    def readonly_page_view(self) -> Any:
        return ReadOnlyDriverPageView(self)


def _probe_unix_socket_active(socket_path: str) -> bool:
    """Return True if ``socket_path`` has an active listener (fail closed on ambiguity)."""
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        return False
    sock = socket.socket(af_unix, socket.SOCK_STREAM)
    try:
        sock.settimeout(0.3)
        sock.connect(socket_path)
        return True
    except OSError as exc:
        if exc.errno in (errno.ECONNREFUSED, errno.ENOENT, errno.ENOTSOCK, errno.ENOTDIR):
            return False
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINPROGRESS):
            return True
        return os.path.exists(socket_path)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def cleanup_stale_profile_locks(profile_path: Path | str) -> tuple[str, ...]:
    """Remove ONLY verified-stale dead same-host Chromium Singleton* / DevToolsActivePort locks.

    Fail-closed guarantees:
    - Refuses path traversal (``..``) and symlinked profile directories.
    - Inspects ``SingletonLock`` symlink target ``<hostname>-<pid>`` without following it:
      removes ONLY when ``<hostname> == socket.gethostname()`` and PID is confirmed dead
      (``ProcessLookupError``). Any live PID, ``PermissionError``, foreign host, or
      unexpected lock type raises ``BrowserDriverError``.
    - Refuses to unlink ``SingletonSocket`` if an active UNIX socket listener responds.
    """
    p = Path(profile_path)
    if ".." in p.parts:
        raise BrowserDriverError(f"Refusing path traversal in profile_path: {p}")
    try:
        st_dir = os.lstat(str(p))
    except FileNotFoundError:
        return ()
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        raise BrowserDriverError(f"Profile path must be a real non-symlink directory: {p}")

    lock_path = p / "SingletonLock"
    try:
        st_lock = os.lstat(str(lock_path))
    except FileNotFoundError:
        st_lock = None

    if st_lock is not None:
        if not stat.S_ISLNK(st_lock.st_mode):
            raise BrowserDriverError(f"Refusing to clobber non-symlink SingletonLock in {p}")
        target = os.readlink(str(lock_path))
        lock_host, sep, pid_str = target.rpartition("-")
        if not sep or not lock_host or not pid_str.isascii() or not pid_str.isdigit():
            raise BrowserDriverError(f"Refusing to clobber unrecognized SingletonLock target {target!r}")
        pid = int(pid_str)
        if pid <= 0:
            raise BrowserDriverError(f"Refusing to clobber invalid SingletonLock PID {pid}")
        local_host = socket.gethostname()
        if lock_host != local_host:
            raise BrowserDriverError(
                f"SingletonLock belongs to foreign host {lock_host!r} (local={local_host!r}); refusing cleanup"
            )
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            raise BrowserDriverError(f"SingletonLock points to live PID {pid} (EPERM); refusing cleanup") from None
        else:
            raise BrowserDriverError(f"SingletonLock points to live Chromium PID {pid}; refusing cleanup")

    sock_path = p / "SingletonSocket"
    try:
        st_sock = os.lstat(str(sock_path))
    except FileNotFoundError:
        st_sock = None
    if st_sock is not None:
        if stat.S_ISLNK(st_sock.st_mode):
            raw_t = os.readlink(str(sock_path))
            probe_t = raw_t if os.path.isabs(raw_t) else str(p / raw_t)
        elif stat.S_ISSOCK(st_sock.st_mode):
            probe_t = str(sock_path)
        else:
            raise BrowserDriverError(f"Refusing to clobber non-socket SingletonSocket in {p}")
        if _probe_unix_socket_active(probe_t):
            raise BrowserDriverError(f"SingletonSocket has an active Chromium listener in {p}; refusing cleanup")

    removed: list[str] = []
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        item = p / name
        try:
            os.lstat(str(item))
        except FileNotFoundError:
            continue
        try:
            item.unlink()
            removed.append(name)
        except FileNotFoundError:
            continue
    return tuple(removed)


def ensure_persist_session_cookies_pref(profile_path: Path | str) -> None:
    """Atomically set ``session.restore_on_startup=1`` + clean exit_type in ``Default/Preferences``.

    Preserves ``is_persistent=0`` (``expires_utc=0``) session cookies across Chromium launches
    without leaving a crashed-exit prompt. Call only when no live Chromium owns the profile.
    """
    p = Path(profile_path)
    if ".." in p.parts or not p.exists() or p.is_symlink():
        return
    default_dir = p / "Default"
    if default_dir.is_symlink():
        return
    default_dir.mkdir(mode=0o700, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    if prefs_path.is_symlink():
        return
    try:
        prefs = json.loads(prefs_path.read_text(encoding="utf-8")) if prefs_path.is_file() else {}
        if not isinstance(prefs, dict):
            prefs = {}
        sess = prefs.get("session")
        prof_section = prefs.get("profile")
        if (
            isinstance(sess, dict)
            and sess.get("restore_on_startup") == 1
            and isinstance(prof_section, dict)
            and prof_section.get("exit_type") == "Normal"
            and prof_section.get("exited_cleanly") is True
        ):
            return
        if not isinstance(sess, dict):
            sess = {}
            prefs["session"] = sess
        sess["restore_on_startup"] = 1
        if not isinstance(prof_section, dict):
            prof_section = {}
            prefs["profile"] = prof_section
        prof_section["exit_type"] = "Normal"
        prof_section["exited_cleanly"] = True
        tmp_path = default_dir / f".Preferences.tmp.{os.getpid()}.{time.time_ns()}"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(prefs, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(prefs_path))
    except (OSError, ValueError):
        pass


def clear_saved_session_tabs(profile_path: Path | str) -> tuple[str, ...]:
    """Remove Chromium saved-tab restore files WITHOUT touching cookies or storage.

    Prevents tab accumulation when ``session.restore_on_startup == 1`` is active so every
    browser launch opens strictly 1 tab while retaining both persistent and session cookies.
    Refuses symlinks and path traversal.
    """
    p = Path(profile_path)
    if ".." in p.parts:
        raise BrowserDriverError(f"Refusing path traversal in profile_path: {p}")
    if not p.exists() or p.is_symlink():
        return ()
    default_dir = p / "Default"
    if not default_dir.is_dir() or default_dir.is_symlink():
        return ()
    removed: list[str] = []
    sessions_dir = default_dir / "Sessions"
    try:
        st_sess = os.lstat(str(sessions_dir))
    except FileNotFoundError:
        st_sess = None
    if st_sess is not None and not stat.S_ISLNK(st_sess.st_mode) and stat.S_ISDIR(st_sess.st_mode):
        try:
            for entry in os.scandir(str(sessions_dir)):
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        os.unlink(entry.path)
                        removed.append(f"Default/Sessions/{entry.name}")
                except OSError:
                    pass
            os.rmdir(str(sessions_dir))
            removed.append("Default/Sessions")
        except OSError:
            pass
    for legacy_name in ("Current Session", "Current Tabs", "Last Session", "Last Tabs"):
        fp = default_dir / legacy_name
        try:
            st_fp = os.lstat(str(fp))
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st_fp.st_mode) or stat.S_ISDIR(st_fp.st_mode):
            continue
        try:
            os.unlink(str(fp))
            removed.append(f"Default/{legacy_name}")
        except OSError:
            pass
    return tuple(removed)


def enforce_single_cdp_tab(client: ActiveCdpClient, keep_target_id: str) -> int:
    """Close every CDP ``page`` target except ``keep_target_id`` and return remaining page count."""
    infos = client.send("Target.getTargets").get("targetInfos") or ()
    extras = [
        str(t.get("targetId") or "")
        for t in infos
        if isinstance(t, Mapping) and t.get("type") == "page" and t.get("targetId") and t.get("targetId") != keep_target_id
    ]
    for tid in extras:
        try:
            client.send("Target.closeTarget", {"targetId": tid})
        except Exception:
            pass
    if extras:
        for _ in range(10):
            rem = [
                t
                for t in (client.send("Target.getTargets").get("targetInfos") or ())
                if isinstance(t, Mapping) and t.get("type") == "page"
            ]
            if len(rem) <= 1:
                return len(rem)
            time.sleep(0.05)
    final_pages = [
        t
        for t in (client.send("Target.getTargets").get("targetInfos") or ())
        if isinstance(t, Mapping) and t.get("type") == "page"
    ]
    return len(final_pages)


def ensure_driver(page_or_driver: Any) -> BrowserDriver:
    """Accept either a ``BrowserDriver`` or a Playwright sync ``Page`` and return a ``BrowserDriver``."""
    if isinstance(page_or_driver, BrowserDriver):
        return page_or_driver
    if (
        hasattr(page_or_driver, "goto")
        and hasattr(page_or_driver, "locator")
        and hasattr(page_or_driver, "screenshot")
        and hasattr(page_or_driver, "url")
    ):
        return PlaywrightPageDriver(page_or_driver)
    raise TypeError(
        f"Expected a BrowserDriver or Playwright sync Page, got {type(page_or_driver).__name__}"
    )


__all__ = [
    "ActiveCdpClient",
    "ActiveCdpElement",
    "ActiveCdpPageDriver",
    "BoundingBox",
    "BrowserDriver",
    "BrowserDriverError",
    "BrowserElement",
    "CdpCommandTimeoutError",
    "CdpConnectionLostError",
    "ElementClickInterceptedError",
    "NavigationResponse",
    "PlaywrightElement",
    "PlaywrightPageDriver",
    "RESERVED_CDP_PORTS",
    "ReadOnlyDriverPageView",
    "UnsafeNavigationUrlError",
    "assert_safe_http_url",
    "cleanup_stale_profile_locks",
    "clear_saved_session_tabs",
    "enforce_single_cdp_tab",
    "ensure_driver",
    "ensure_persist_session_cookies_pref",
]
