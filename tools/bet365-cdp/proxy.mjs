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
    const entry = pub && pub.bookmakers && typeof pub.bookmakers === 'object' ? pub.bookmakers[key] : null;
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
export async function attachProxyAuth(session, proxySpec) {
  if (!proxySpec || !proxySpec.enabled) return;
  if (proxySpec.error) throw new Error(`Proxy fail-closed (${proxySpec.bookmaker}): ${proxySpec.error}`);
  if (!proxySpec.username) return;
  await session.send('Fetch.enable', {handleAuthRequests: true});
  session.on('Fetch.authRequired', ({requestId, authChallenge}) => {
    // Prihlasovacie údaje patria len proxy serveru. HTTP basic auth challenge samotného webu
    // (source !== 'Proxy') alebo neznámy zdroj (fail-closed) ich nesmie dostať nikdy – zrušíme ich.
    const source = authChallenge && authChallenge.source;
    const useCreds = source === 'Proxy';
    session.send('Fetch.continueWithAuth', {
      requestId,
      authChallengeResponse: useCreds
        ? {
          response: 'ProvideCredentials',
          username: proxySpec.username,
          password: proxySpec.password || '',
        }
        : {response: 'CancelAuth'},
    }).catch(() => {});
  });
  session.on('Fetch.requestPaused', ({requestId}) => {
    session.send('Fetch.continueRequest', {requestId}).catch(() => {});
  });
}

// Vytvorí izolovaný CDP BrowserContext s vlastným proxyServer. Ak je proxy zapnutá a zlyhá, NIKDY nespadne na direct!
export async function createIsolatedContextTarget(browserSession, proxySpec, {background = false} = {}) {
  if (!proxySpec || !proxySpec.enabled) {
    const {targetId} = await browserSession.send('Target.createTarget', {url: 'about:blank', newWindow: true, background});
    return {targetId, browserContextId: null, effectiveRoute: 'direct'};
  }
  if (proxySpec.error || !proxySpec.chromeProxyServer) {
    throw new Error(`Proxy fail-closed (${proxySpec.bookmaker}): ${proxySpec.error || 'missing_proxy_server'}`);
  }
  const {browserContextId} = await browserSession.send('Target.createBrowserContext', {
    disposeOnDetach: false,
    proxyServer: proxySpec.chromeProxyServer,
    proxyBypassList: '<-loopback>',
  });
  try {
    const {targetId} = await browserSession.send('Target.createTarget', {
      url: 'about:blank',
      browserContextId,
      newWindow: true,
      background,
    });
    return {targetId, browserContextId, effectiveRoute: proxySpec.effectiveRoute};
  } catch (e) {
    await browserSession.send('Target.disposeBrowserContext', {browserContextId}).catch(() => {});
    throw e;
  }
}
