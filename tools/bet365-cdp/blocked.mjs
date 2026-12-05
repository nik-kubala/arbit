// Zdieľaná detekcia prístupových blokácií (401/403/407/429/HTML challenge) a odoslanie `__surebet_blocked` (C6/C10).
// Zabraňuje duplikácii rovnakej blokovacej logiky v každom JS kolektore.
import {looksHtml, reportChallenge} from './plan.mjs';

export const RESTRICTED_HTTP = new Set([401, 403, 407, 429]);

export function classifyResponseStatus(status, bodyText = '') {
  if (RESTRICTED_HTTP.has(Number(status))) return {blocked: true, reason: String(status)};
  if (Number(status) === 200 && looksHtml(bodyText)) return {blocked: true, reason: 'challenge'};
  return {blocked: false, reason: null};
}

export async function reportBlocked(d, origin, status, {via = null, untilSec = 1800} = {}) {
  const reason = String(status);
  if (reason === 'challenge') {
    await reportChallenge(d, origin, via);
    return;
  }
  const now = d.now();
  await d.upload({
    url: origin + '/__surebet_blocked',
    body: null,
    data: {status: reason, until: (now + untilSec) * 1000},
    ...(via ? {via} : {}),
  });
}
