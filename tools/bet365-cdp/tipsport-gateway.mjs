import {gzipSync} from 'node:zlib';

// Bežný upload sa môže iba zaradiť do fronty. C4 potrebuje potvrdenie brány pre túto konkrétnu snímku.
export function gatewayVerification(api, internal = () => {}) {
  return {
    async uploadVerified(item) {
      const json = JSON.stringify({items: [item]});
      const body = gzipSync(json);
      let accepted = false;
      try {
        const r = await api('/api/ingest', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Gzip': '1'}, body});
        if (r.ok) {
          const ack = await r.json();
          accepted = ack.ok === true && ack.accepted === 1 && Object.keys(ack.rejected ?? {}).length === 0;
        }
      } catch { /* nedoručené; úspech HTTP požiadavky voči stávkovke nestačí */ }
      internal(accepted ? 1 : 0, accepted ? Buffer.byteLength(json) : 0, body.length);
      return accepted;
    },
    async verifyResult(request_id, ok, error) {
      try {
        const r = await api('/api/ingest-verify-result', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({request_id, ok, ...(error ? {error} : {})})});
        return r.ok;
      } catch { return false; } // čakateľ v spoločnej fronte sám vyprší
    },
  };
}

// Aj navigácia môže byť odmietnutá skôr než prvá API odpoveď. Hlavičky sa neukladajú.
export async function watchDocumentDenial(session, deny) {
  const {frameTree} = await session.send('Page.getFrameTree');
  const id = frameTree?.frame?.id;
  if (!id) throw Error('Neznáma hlavná karta');
  session.on('Network.responseReceived', ({frameId, type, response}) => {
    if (frameId !== id || type !== 'Document') return;
    if ([401, 403, 429].includes(response?.status)) deny(response.status);
    else if (Object.entries(response?.headers ?? {}).some(([k, v]) => k.toLowerCase() === 'cf-mitigated' && v === 'challenge')) deny('challenge');
  });
}

// Kontrola výsledku spoločného resolvera, nie druhý výber trasy.
export function assertTipsportRoute(spec, proxyFile) {
  if (spec?.bookmaker !== 'tipsport' || spec.error) throw Error('Neplatná trasa pre Tipsport');
  if (proxyFile && spec.source === 'proxies.json' && spec.enabled === false &&
      spec.effectiveRoute === 'explicit-direct' && spec.chromeProxyServer === 'direct://') return;
  if (!proxyFile || spec.enabled !== true || spec.source !== 'proxies.json') throw Error('Tipsport vyžaduje vlastnú povolenú proxy; direct je zakázaný');
  if (spec.credentialsRef || spec.username || spec.password) throw Error('Tipsport: autentifikovaná proxy čaká na spoločnú opravu rozsahu poverení');
}
