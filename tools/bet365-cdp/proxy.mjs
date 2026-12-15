// Per-bookmaker fail-closed proxy konfigurácia pre Node/CDP zberače (C9).
// Číta centrálny `proxies.json` (`SUREBET_PROXIES_FILE`) alebo `bookmakers.json` (`SUREBET_BOOKMAKERS_CONFIG`),
// rieši tajomstvá z `proxy_secrets.json` (0600) alebo env premennej, a vytvára izolovaný Chrome BrowserContext
// pre konkrétneho bookmakera (`Target.createBrowserContext({proxyServer})`), aby nastavenie jednej stávkovky
// nikdy neovplyvnilo ostatné. Nikdy nespadne potichu na priame spojenie a nikdy neloguje heslá.
import fs from 'node:fs';
import path from 'node:path';
import {loadBookmakerConfig} from './bookmaker-config.mjs';

export const VALID_PROTOCOLS = new Set(['http', 'https', 'socks5', 'socks5h']);
const HOST_RE = /^[A-Za-z0-9._:\[\]-]{1,253}$/;
const CRED_URL_RE = /([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)([^/\s@]+)@/g;

export function redactProxyText(text) {
  return String(text || '').replace(CRED_URL_RE, '$1***@');
}

function loadJsonSafe(filePath) {
  if (!filePath) return null;
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf8'));
  } catch (_) {
    return null;
  }
}

function resolveSecret(credentialsRef, secretsObj) {
  if (!credentialsRef) return {username: null, password: null, error: null};
  const ref = String(credentialsRef).trim();
  if (ref.startsWith('env:')) {
    const raw = process.env[ref.slice(4).trim()] || '';
    if (!raw) return {username: null, password: null, error: `missing_proxy_secret:${ref}`};
    const idx = raw.indexOf(':');
    return idx >= 0
      ? {username: raw.slice(0, idx), password: raw.slice(idx + 1), error: null}
      : {username: raw, password: '', error: null};
  }
  const rec = secretsObj && typeof secretsObj === 'object' ? secretsObj[ref] : null;
  if (rec && typeof rec === 'object' && rec.username !== undefined) {
    return {username: String(rec.username || ''), password: String(rec.password || ''), error: null};
  }
  const envKey = `SUREBET_PROXY_CRED_${ref.replace(/[^A-Za-z0-9_]/g, '_').toUpperCase()}`;
  const envRaw = process.env[envKey] || '';
  if (envRaw) {
    const idx = envRaw.indexOf(':');
    return idx >= 0
      ? {username: envRaw.slice(0, idx), password: envRaw.slice(idx + 1), error: null}
      : {username: envRaw, password: '', error: null};
  }
  return {username: null, password: null, error: `missing_proxy_secret:${ref}`};
}

export function resolveSiteProxy(siteKey, {
  proxiesFile = process.env.SUREBET_PROXIES_FILE || '',
  secretsFile = '',
  bookmakersConfigPath = process.env.SUREBET_BOOKMAKERS_CONFIG || '',
} = {}) {
  const key = String(siteKey || '').trim().toLowerCase();
  const pf = String(proxiesFile || '').trim();
  const sf = secretsFile || (pf ? path.join(path.dirname(pf), 'proxy_secrets.json') : '');
  const secrets = loadJsonSafe(sf) || {};

  if (pf) {
    const pub = loadJsonSafe(pf);
    const entries = pub?.bookmakers;
    if (!entries || typeof entries !== 'object' || Array.isArray(entries)
        || (Object.hasOwn(entries, key) && typeof entries[key]?.enabled !== 'boolean')) {
      return {bookmaker: key, enabled: true, source: 'proxies.json', error: 'invalid_proxy_config',
        effectiveRoute: 'blocked:invalid_proxy_config'};
    }
    const entry = entries[key];
    if (key === 'tipsport' && entry?.mode === 'direct') {
      if (entry.enabled) return {bookmaker: key, enabled: true, source: 'proxies.json', error: 'conflicting_proxy_mode'};
      return {bookmaker: key, enabled: false, protocol: 'direct', chromeProxyServer: 'direct://',
        source: 'proxies.json', effectiveRoute: 'explicit-direct', error: null};
    }
    if (entry && entry.enabled) {
      const protocol = String(entry.protocol || 'http').trim().toLowerCase();
      if (!VALID_PROTOCOLS.has(protocol)) {
        return {bookmaker: key, enabled: true, protocol, host: null, port: null, username: null, password: null,
          source: 'proxies.json', error: `invalid_protocol:${protocol}`, effectiveRoute: `blocked:invalid_protocol:${protocol}`};
      }
      const host = typeof entry.host === 'string' ? entry.host.trim() : '';
      const port = Number(entry.port);
      if (!host || !HOST_RE.test(host) || !Number.isInteger(port) || port < 1 || port > 65535) {
        return {bookmaker: key, enabled: true, protocol, host: null, port: null, username: null, password: null,
          source: 'proxies.json', error: 'proxy_host_or_port_invalid', effectiveRoute: 'blocked:proxy_host_or_port_invalid'};
      }
      const sec = resolveSecret(entry.credentials_ref, secrets);
      const chromeScheme = protocol === 'socks5h' ? 'socks5' : protocol;
      return {
        bookmaker: key,
        enabled: true,
        protocol,
        chromeProxyServer: `${chromeScheme}://${host}:${port}`,
        host,
        port,
        username: sec.username,
        password: sec.password,
        credentialsRef: entry.credentials_ref || null,
        source: 'proxies.json',
        error: sec.error,
        effectiveRoute: sec.error ? `blocked:${sec.error}` : `${protocol}://${host}:${port}`,
      };
    }
  }

  if (bookmakersConfigPath) {
    try {
      const loaded = loadBookmakerConfig({configPath: bookmakersConfigPath});
      const bk = loaded.bookmakers[key];
      if (bk && bk.proxy && bk.proxy.mode && bk.proxy.mode !== 'direct') {
        const sec = resolveSecret(bk.proxy.credentials_ref, secrets);
        const chromeScheme = bk.proxy.mode === 'socks5h' ? 'socks5' : bk.proxy.mode;
        return {
          bookmaker: key,
          enabled: true,
          protocol: bk.proxy.mode,
          chromeProxyServer: `${chromeScheme}://${bk.proxy.host}:${bk.proxy.port}`,
          host: bk.proxy.host,
          port: bk.proxy.port,
          username: sec.username,
          password: sec.password,
          credentialsRef: bk.proxy.credentials_ref || null,
          source: 'bookmakers.json',
          error: sec.error,
          effectiveRoute: sec.error ? `blocked:${sec.error}` : `${bk.proxy.mode}://${bk.proxy.host}:${bk.proxy.port}`,
        };
      }
    } catch (e) {
      return {bookmaker: key, enabled: true, protocol: 'unknown', host: null, port: null, username: null, password: null,
        source: 'bookmakers.json', error: redactProxyText(e.message), effectiveRoute: 'blocked:config_error'};
    }
  }

  return {
    bookmaker: key,
    enabled: false,
    protocol: 'direct',
    chromeProxyServer: null,
    host: null,
    port: null,
    username: null,
    password: null,
    credentialsRef: null,
    source: 'direct',
    error: null,
    effectiveRoute: 'direct',
  };
}

// Pripojí CDP `Fetch.authRequired` handler iba k relácii danej karty (izolovaný kontext), bez logovania hesiel.
// `gate(params)` = kontrola typu/rámcového pôvodu pred povolením (browser-budget.mjs admitType): vráti false =
// požiadavka zlyhá ešte pred odoslaním a nespotrebuje permit. Permit sa pýta LEN na to, čo gate prepustí –
// tak sa každá sieťová emisia rezervuje v AdaptiveRate práve raz a žiadna neobíde rozpočet.
export async function attachProxyAuth(session, proxySpec, permit = null, gate = null) {
  if (proxySpec?.enabled && proxySpec.error) throw new Error(`Proxy fail-closed (${proxySpec.bookmaker}): ${proxySpec.error}`);
  const auth = Boolean(proxySpec?.enabled && proxySpec.username);
  if (!auth && !permit) return;
  if (auth) session.on('Fetch.authRequired', ({requestId, authChallenge}) =>
    session.send('Fetch.continueWithAuth', {requestId, authChallengeResponse: authChallenge?.source === 'Proxy'
      ? {response: 'ProvideCredentials', username: proxySpec.username, password: proxySpec.password || ''}
      : {response: 'CancelAuth'}}).catch(() => {}));
  session.on('Fetch.requestPaused', async (params, sessionId) => {
    if (sessionId) return;                    // ploché child relácie (rámce) admittyje resource-ledger.mjs
    const requestId = params && params.requestId;
    // Response-stage pauza (kód alebo chyba odpovede): len prepustiť – rozpočet rezervuje request-stage (žiadne dvojité počítanie);
    // samotný verdikt 302/401/403/429/challenge číta účtovníctvo z Network udalostí.
    if (params && (params.responseStatusCode != null || params.responseErrorReason != null)) {
      await session.send('Fetch.continueRequest', {requestId}).catch(() => {});
      return;
    }
    let ok = false;
    try {
      if (!gate || gate(params)) {
        ok = !permit;
        try { if (permit) ok = await permit(); } catch (_) { /* bez povolenia nič neodoslať */ }
      }
    } catch (_) { ok = false; }               // chyba brány typov = fail closed, nič neodoslať
    await session.send(ok ? 'Fetch.continueRequest' : 'Fetch.failRequest',
      ok ? {requestId} : {requestId, errorReason: 'Aborted'}).catch(() => {});
  });
  // requestStage Response je potrebný pre dôkaz prístupového odmietnutia na dokumente: pri intercepte len
  // vo fáze požiadavky redirect reťaz (302 údržba/prihlásenie) v Network udalostiach vôbec nevidno, takže
  // by sa tiché presmerovanie zozbieralo ako ponuka. Odozva sa pustí hneď ďalej – verdikt čítajú
  // Network udalosti (resource-ledger.mjs), nie dvojitá rezervácia rozpočtu.
  await session.send('Fetch.enable', {handleAuthRequests: auth,
    patterns: [{urlPattern: '*', requestStage: 'Request'}, {urlPattern: '*', requestStage: 'Response'}]});
}

// Vytvorí izolovaný CDP BrowserContext s vlastným proxyServer. Ak je proxy zapnutá a zlyhá, NIKDY nespadne na direct!
// `isolate` = izolovaný kontext aj bez proxy (priama trasa sa NEMENÍ – kontext nemá proxyServer kľúč):
// čisté úložisko/service workre pre kontrolovaný zdroj, nezávisle od histórie zdieľaného profilu.
// `disposeOnDetach` = kontext zanikne s reláciou, ktorá ho vytvorila (volajúci ju drží počas života karty),
// takže nezostane visieť ani pri páde procesu.
export async function createIsolatedContextTarget(browserSession, proxySpec, {background = false, isolate = false, disposeOnDetach = false} = {}) {
  if (!isolate && !proxySpec?.enabled && proxySpec?.effectiveRoute !== 'explicit-direct') {
    const {targetId} = await browserSession.send('Target.createTarget', {url: 'about:blank', newWindow: true, background});
    return {targetId, browserContextId: null, effectiveRoute: 'direct'};
  }
  const needsProxy = Boolean(proxySpec?.enabled || proxySpec?.effectiveRoute === 'explicit-direct');
  if (needsProxy && (proxySpec.error || !proxySpec.chromeProxyServer)) {
    throw new Error(`Proxy fail-closed (${proxySpec.bookmaker}): ${proxySpec.error || 'missing_proxy_server'}`);
  }
  const {browserContextId} = await browserSession.send('Target.createBrowserContext', {
    disposeOnDetach,
    ...(needsProxy ? {proxyServer: proxySpec.chromeProxyServer, proxyBypassList: '<-loopback>'} : {}),
  });
  try {
    const {targetId} = await browserSession.send('Target.createTarget', {
      url: 'about:blank',
      browserContextId,
      newWindow: true,
      background,
    });
    return {targetId, browserContextId, effectiveRoute: proxySpec?.effectiveRoute || 'direct'};
  } catch (e) {
    await browserSession.send('Target.disposeBrowserContext', {browserContextId}).catch(() => {});
    throw e;
  }
}
