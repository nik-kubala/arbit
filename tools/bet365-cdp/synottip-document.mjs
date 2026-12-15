import {retryAfter} from './adaptive-rate.mjs';

// Location môže obsahovať jednorazový kľúč aj v ceste, subdoméne alebo userinfo.
// Kategória opisuje len tvar trasy, nie dôvod odpovede ani povolenie pokračovať.
function targetKind(path) {
  if (/^\/(?:sk|en)?\/?$/.test(path)) return 'landing';
  if (/^\/live\/[^/]+\/\d+\/?$/.test(path)) return 'live_route';
  if (/^\/zapas\/[^/]+\/?$/.test(path)) return 'event_route';
  const route = path.replace(/^\/(?:sk|en)\//, '/').replace(/\/$/, '');
  if (route === '/login' || route === '/prihlasenie') return 'login';
  if (['/maintenance','/udrzba','/offline'].includes(route)) return 'maintenance';
  if (route === '/challenge') return 'challenge';
  if (route === '/najtipovanejsie') return 'offer';
  return 'other';
}

// Aj krátky čitateľný segment môže byť tajný. Zachovaj len verejné názvy, nikdy nedekóduj cestu.
const publicHosts = new Set(['sport.synottip.sk', 'www.synottip.sk', 'synottip.sk']);
const publicSegments = new Set(['', 'sk', 'en', 'login', 'prihlasenie', 'maintenance', 'udrzba',
  'offline', 'challenge', 'najtipovanejsie', 'live', 'zapas', 'kurzy', 'sport', 'reset', 'error']);

function destination(values, origin) {
  if (!values.length) return {relation:'absent', location:null, redacted:false};
  if (values.length !== 1) return {relation:'ambiguous', location:null, redacted:true};
  try {
    const raw = values[0];
    if (typeof raw !== 'string' || raw.length > 8192 || !raw.trim() ||
        /[\x00-\x1f\x7f\\]|%(?![\da-f]{2})/i.test(raw)) throw Error();
    const u = new URL(raw, origin + '/');
    if (!['http:', 'https:'].includes(u.protocol)) throw Error();
    const same = u.origin === origin;
    const host = publicHosts.has(u.hostname) ? u.hostname : '<redacted>';
    // Najviac šesť segmentov a značka skrátenia. Parametre trás nie sú názvy ani pri zhode.
    const parts = u.pathname.slice(1).split('/', 7);
    let parameters = false;
    const path = parts.slice(0, 6).map(part => {
      if (parameters || !publicSegments.has(part)) return '<redacted>';
      parameters = part === 'reset' || part === 'live' || part === 'zapas';
      return part;
    });
    if (parts.length > 6) path.push('<redacted>');
    const location = `${u.protocol}//${host}/${path.join('/')}`;
    return {relation:same ? 'same-origin' : 'cross-origin', target_kind:same ? targetKind(u.pathname) : 'external',
      location, redacted:!same || location !== u.href};
  } catch { return {relation:'invalid', location:null, redacted:true}; }
}

// Pasívne, bez CDP send: účtovníctvo dokumentu ďalej rozhoduje samo; nikdy nepokračuj na Location.
export function observeSynottipDocument(session, mainFrame, origin, report) {
  let captured = false;
  session.on('Fetch.requestPaused', (p, child) => {
    if (captured || child || !mainFrame || !p || typeof p !== 'object' || p.frameId !== mainFrame || p.resourceType !== 'Document' ||
        p.request?.method !== 'GET' || p.request.url !== origin + '/' || !(typeof p.responseStatusCode === 'number' && p.responseStatusCode >= 200)) return;
    captured = true;
    const headers = Array.isArray(p.responseHeaders) ? p.responseHeaders : [];
    const values = name => headers.filter(h => h && typeof h.name === 'string' && h.name.toLowerCase() === name).map(h => h.value);
    const rawMime = values('content-type')[0];
    const mime = typeof rawMime === 'string' ? rawMime.split(';', 1)[0].trim().toLowerCase() : '';
    const reqHeaders = p.request.headers && typeof p.request.headers === 'object' ? p.request.headers : {};
    report({url:origin + '/', status:p.responseStatusCode, ...destination(values('location'), origin),
      mime:!mime ? null : ['text/html','text/plain','application/json','application/xhtml+xml'].includes(mime) ? mime : 'other',
      cookie_header_seen:Object.keys(reqHeaders).some(k => k.toLowerCase() === 'cookie'),
      set_cookie_seen:headers.some(h => h && typeof h.name === 'string' && h.name.toLowerCase() === 'set-cookie'),
      retry_after_s:retryAfter(values('retry-after')[0], Date.now()/1000),
      challenge:values('cf-mitigated').some(v => typeof v === 'string' && v.trim().toLowerCase() === 'challenge')});
  });
}
