import {gzip} from 'node:zlib';

function gzipAsync(payload) {
  return new Promise((resolve, reject) => gzip(payload, (err, buf) => (err ? reject(err) : resolve(buf))));
}

export function tipsportRetries(previous, duration, reason, planExpired, collector) {
  // Výpadok plánu ukončí aj zdravú kartu. Novú aj tak nepovolí bez čerstvého plánu.
  if (reason === 'stopped' && planExpired && collector.stat.ok > 0 &&
      collector.blockedUntil <= collector.d.now()) return 0;
  return duration >= 600 ? 0 : Math.min(previous + 1, 8);
}

// Bežný upload sa môže iba zaradiť do fronty. C4 potrebuje potvrdenie brány pre túto konkrétnu snímku.
export function gatewayVerification(api, internal = () => {}) {
  return {
    async uploadVerified(item) {
      const json = JSON.stringify({items: [item]});
      const body = await gzipAsync(json);
      let accepted = false;
      try {
        const r = await api('/api/ingest', {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-Gzip': '1', 'X-Surebet-Site': 'tipsport'},
          body,
        });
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

// Kontrola výsledku spoločného resolvera, nie druhý výber trasy.
export function assertTipsportRoute(spec, proxyFile) {
  if (spec?.bookmaker !== 'tipsport' || spec.error) throw Error('Neplatná trasa pre Tipsport');
  if (proxyFile && spec.source === 'proxies.json' && spec.enabled === false &&
      spec.effectiveRoute === 'explicit-direct' && spec.chromeProxyServer === 'direct://') return;
  if (!proxyFile || spec.enabled !== true || spec.source !== 'proxies.json') throw Error('Tipsport vyžaduje vlastnú povolenú proxy; direct je zakázaný');
  if (spec.credentialsRef || spec.username || spec.password) throw Error('Tipsport: autentifikovaná proxy čaká na spoločnú opravu rozsahu poverení');
}
