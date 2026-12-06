// Natívny HTTP transport Tipsport PREMATCH: anonymný, zámerne identifikovaný, bez prehliadača.
//
// Pravidlá (schválený profil, nie náhrada po odmietnutí):
//   - len publikované offer cesty `/rest/offer/…` na jediný origin; iná cesta sa odmietne lokálne
//     (`s: -4`) a na sieť nevyjde nič – žiadny fallback na inú značku, cestu ani hostiteľa.
//   - anonymné: žiadne cookies, prihlásenie, tokeny ani hlavičky napodobňujúce prehliadač; jediná
//     identita je poctivý User-Agent kolektora. TLS sa neovplyvňuje, antiblok sa neobchádza,
//     proxy sa nenastavuje, presmerovanie sa nesleduje, žiadna požiadavka sa neopakuje.
//   - priamy klient node:http/https.request (nie fetch/undici): 401/403/407/429 sa vracajú
//     presne ako ich server poslal (undici 407 maskuje na sieťovú chybu – to tu nehrozí);
//     3xx je fail-closed zamietnutie `s: 'redirect'` s nulovým follow-up hopom.
//   - dekódované telo sa číta so streamingovým limitom `maxLen`: po prekročení sa spojenie zničí
//     a nečítané bajty sa nedočítavajú (veľká odpoveď nezaťaží pamäť ani linku).
//   - 401/403/407/429/challenge/redirect prechádzajú do zdieľaného fail-closed spracovania zberača.
// `origin` je len testovacia štruktúra (localhost atrapy); produkčná výzva ho neprepisuje.
import http from 'node:http';
import https from 'node:https';
import zlib from 'node:zlib';
import {pipeline} from 'node:stream';
import {TIPSPORT_ORIGIN} from './tipsport.mjs';

export const USER_AGENT = 'surebet-tipsport-prematch/1.0 (+https://github.com/miroslavmacko9-dev/surebet-scanner)';
// Povolené publikované offer cesty: znaky, ktoré reálne požiadavky používajú (žiadne % ani ..).
const PATH_RE = /^\/rest\/offer\/[A-Za-z0-9/?&=._-]{1,200}$/;

function once(mod, url, options, payload) {
  // Jedna požiadavka, nulové opakovanie. Rozlíši: {res} hlavičky prijaté / {error} transportná chyba.
  return new Promise(resolve => {
    const req = mod.request(url, options, res => resolve({res}));
    req.setTimeout(20000, () => req.destroy(new Error('timeout')));
    req.once('error', error => resolve({error}));
    if (payload) req.write(payload);
    req.end();
  });
}

async function readCapped(res, maxLen) {
  // Dekódované telo s tvrdým streamingovým stropom: cez limit sa spojenie zničí, nič sa nedočíta.
  const enc = String(res.headers['content-encoding'] || '').toLowerCase();
  let stream = res;
  if (enc === 'gzip') stream = zlib.createGunzip();
  else if (enc === 'deflate') stream = zlib.createInflate();
  else if (enc === 'br') stream = zlib.createBrotliDecompress();
  else if (enc) { res.destroy(); return 'unknown_encoding'; }
  if (stream !== res) pipeline(res, stream, () => {}); // prerušený prenos ukončí aj dekodér
  const chunks = [];
  let size = 0;
  try {
    for await (const chunk of stream) {
      size += chunk.length;
      if (size > maxLen) { res.destroy(); return 'too_large'; }
      chunks.push(chunk);
    }
  } catch (_) {
    res.destroy();
    return 'decode_error';
  }
  return Buffer.concat(chunks).toString('utf8');
}

export function createNativeTransport({origin = TIPSPORT_ORIGIN} = {}) {
  const base = new URL(origin);
  const mod = base.protocol === 'https:' ? https : http;
  // Rovnaký výstupný tvar ako fetchExpression v stránke: JSON text {s, t?, retry?, e?}.
  return async function nativeTransport(path, body, maxLen) {
    try {
      if (typeof path !== 'string' || !PATH_RE.test(path) || path.includes('..')) {
        return JSON.stringify({s: -4});            // mimo publikovanej ponuky: lokálne odmietnutie, žiadna sieť
      }
      const payload = body ? JSON.stringify(body) : null;
      const {res, error} = await once(mod, new URL(path, base), {
        agent: false, signal: AbortSignal.timeout(20000),
        method: payload ? 'POST' : 'GET',
        headers: {
          'Accept': 'application/json',
          'Accept-Encoding': 'gzip, deflate, br',
          'User-Agent': USER_AGENT,
          ...(payload ? {'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(payload)} : {}),
        },
      }, payload);
      if (error) return JSON.stringify({s: 0, e: String(error && (error.code || error.name) || error).slice(0, 40)});
      const retry = res.headers['retry-after'] || null;
      const mime = (res.headers['content-type'] || '').split(';', 1)[0].trim().toLowerCase();
      const meta = {retry, http_status: res.statusCode,
        content_type: /^[a-z0-9.+-]{1,63}\/[a-z0-9.+-]{1,63}$/.test(mime) ? mime : null};
      const ray = res.headers['cf-ray'];
      if (typeof ray === 'string' && /^[a-f0-9]{16}(?:-[A-Z]{3})?$/.test(ray)) meta.cf_ray = ray;
      if (res.statusCode >= 300 && res.statusCode < 400) {
        res.destroy();
        return JSON.stringify({s: 'redirect', ...meta});
      }
      if (res.headers['cf-mitigated'] === 'challenge') {
        res.destroy();
        return JSON.stringify({s: 'challenge', ...meta});
      }
      if (res.statusCode !== 200) {
        res.destroy();
        return JSON.stringify({s: res.statusCode, ...meta});
      }
      const t = await readCapped(res, maxLen);
      if (t === 'too_large') return JSON.stringify({s: -3});
      if (t === 'unknown_encoding' || t === 'decode_error') return JSON.stringify({s: 0, e: t});
      return JSON.stringify({s: 200, t, ...meta});
    } catch (e) {
      return JSON.stringify({s: 0, e: String(e && (e.code || e.name) || e).slice(0, 40)});
    }
  };
}
