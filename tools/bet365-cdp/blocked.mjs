// Zdieľaná detekcia prístupových blokácií (401/403/407/429/HTML challenge) a odoslanie `__surebet_blocked` (C6/C10).
// Zabraňuje duplikácii rovnakej blokovacej logiky v každom JS kolektore.
import {looksHtml, reportChallenge} from './plan.mjs';

export const RESTRICTED_HTTP = new Set([401, 403, 407, 429]);

export function normalizeBlockedStatus(status) {
  if (typeof status === 'number' && Number.isFinite(status)) return status;
  const s = String(status).trim();
  return /^\d+$/.test(s) ? Number(s) : s;
}

export function classifyResponseStatus(status, bodyText = '') {
  const code = Number(status);
  if (RESTRICTED_HTTP.has(code)) return {blocked: true, reason: code};
  if (code === 200 && looksHtml(bodyText)) return {blocked: true, reason: 'challenge'};
  return {blocked: false, reason: null};
}

export async function reportBlocked(d, origin, status, {via = null, untilSec = 1800} = {}) {
  const normalized = normalizeBlockedStatus(status);
  if (normalized === 'challenge') {
    await reportChallenge(d, origin, via);
    return;
  }
  const now = d.now();
  await d.upload({
    url: origin + '/__surebet_blocked',
    body: null,
    data: {status: normalized, until: (now + untilSec) * 1000},
    ...(via ? {via} : {}),
  });
}
