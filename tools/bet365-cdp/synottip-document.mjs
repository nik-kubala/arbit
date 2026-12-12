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

function destination(values, origin) {
  if (!values.length) return {relation:'absent', location:null, redacted:false};
  if (values.length !== 1) return {relation:'ambiguous', location:null, redacted:true};
  try {
    if (!values[0].trim()) throw Error();
    const u = new URL(values[0], origin + '/');
    if (!['http:', 'https:'].includes(u.protocol)) throw Error();
    const same = u.origin === origin;
    if (!same) return {relation:'cross-origin', target_kind:'external', location:null, redacted:true};
    const kind = targetKind(u.pathname);
    const known = ['landing','login','maintenance','challenge','offer'].includes(kind);
    return {relation:'same-origin', target_kind:kind, location:origin + (known ? u.pathname : '/<redacted>'),
      redacted:!known || !!(u.username || u.password || u.search || u.hash)};
  } catch { return {relation:'invalid', location:null, redacted:true}; }
}

// Pasívne, bez CDP send: účtovníctvo dokumentu ďalej rozhoduje samo; nikdy nepokračuj na Location.
export function observeSynottipDocument(session, mainFrame, origin, report) {
  let captured = false;
  session.on('Fetch.requestPaused', (p, child) => {
    if (captured || child || !mainFrame || p.frameId !== mainFrame || p.resourceType !== 'Document' ||
        p.request?.method !== 'GET' || p.request.url !== origin + '/' || !(p.responseStatusCode >= 200)) return;
    captured = true;
    const headers = Array.isArray(p.responseHeaders) ? p.responseHeaders : [];
    const values = name => headers.filter(h => h.name.toLowerCase() === name).map(h => h.value);
    const mime = (values('content-type')[0] || '').split(';',1)[0].trim().toLowerCase();
    report({url:origin + '/', status:p.responseStatusCode, ...destination(values('location'), origin),
      mime:!mime ? null : ['text/html','text/plain','application/json','application/xhtml+xml'].includes(mime) ? mime : 'other',
      cookie_header_seen:Object.keys(p.request.headers || {}).some(k => k.toLowerCase() === 'cookie'),
      set_cookie_seen:headers.some(h => h.name.toLowerCase() === 'set-cookie'),
      retry_after_s:retryAfter(values('retry-after')[0], Date.now()/1000), challenge:values('cf-mitigated').includes('challenge')});
  });
}
