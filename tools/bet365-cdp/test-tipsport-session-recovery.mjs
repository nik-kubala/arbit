// Regresné testy R24 pre Tipsport 401 SESSION_DOES_NOT_EXIST po rotácii relácie (bez Chrome a bez siete):
// (a) 1× prísne ohraničená obnova čerstvej karty pri 401 SESSION_DOES_NOT_EXIST tesne po vypršaní zdravej relácie
//     (replay incidentu proxmox2 2026-12-17 07:06:10 -> 07:06:15 -> 07:06:17), bez zásahu do AdaptiveRate/tempa.
// (b) Opakované/po sebe idúce 401 SESSION_DOES_NOT_EXIST (2. čerstvá karta, cez reštart, krátke flap epizódy
//     v 600 s cooldowne, studený štart bez nedávnej expirácie, zastaraná expirácia >180 s, poškodený záznam,
//     skok hodín dozadu) okamžite spúšťajú fail-closed auth_required (ACCESS-STOP).
// (c) Ne-SESSION_DOES_NOT_EXIST 401, 403, 407, ne-aplikačné 429, redirect, Cloudflare challenge aj HTTP 200 HTML
//     okamžite spúšťajú fail-closed ACCESS-STOP hneď na 1. zásah aj bezprostredne po vypršaní relácie.
import assert from 'node:assert/strict';
import {
  TipsportCollector,
  FRESH_SESSION_EXPIRED_WINDOW_SEC,
  FRESH_SESSION_RETRY_COOLDOWN_SEC,
} from './tipsport.mjs';

const FUTURE = '2026-12-25T18:00:00.000+01:00';
const v2page = () => ({
  pagination: {page: 1, nextPage: false, limit: 3000, offset: 0},
  offerSuperSports: [{
    id: {superSportId: 20}, name: 'Hádzaná', matchesTotalCount: 1,
    tabs: [{
      matchView: '20', subTabs: [],
      offerCompetitionAnnuals: [{
        name: 'Liga',
        matches: [{
          id: 8424987, nameFull: 'A - B', dateClosed: FUTURE, inLive: false,
          superSportId: 20, competitionId: 100, competitionAnnualId: 6010,
          participantHome: 'A', participantVisiting: 'B', url: '/x',
          countEventTables: 1, oppRows: [],
        }],
      }],
    }],
  }],
});
const OK = () => ({s: 200, t: JSON.stringify(v2page()), retry: null});
const EXPIRED = {
  s: 401, http_status: 401, retry: null,
  content_type: 'application/json', cf_ray: 'a65e1520a92446d5-BTS',
  error_code: 'SESSION_DOES_NOT_EXIST',
};

function makeWorld(reply, {startAt = 1_800_000_000, saved = {}} = {}) {
  const w = {
    at: startAt,
    saved: JSON.parse(JSON.stringify(saved)),
    markers: [],
    sent: 0,
  };
  w.d = {
    now: () => w.at,
    sleep: async ms => { w.at += ms / 1000; },
    plan: () => ({disabled: []}),
    off: () => false,
    load: () => w.saved,
    save: patch => Object.assign(w.saved, patch),
    cfg: {},
    networkPaced: true,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    evalAsync: async () => { w.sent++; return reply(); },
    upload: async item => w.markers.push(item),
  };
  w.blocks = () => w.markers.filter(m => m.url.endsWith('/__surebet_blocked'));
  return w;
}

// --- (a) Live Proxmox2 incident replay: mature 0.68 rps session expires -> fresh tab 401 -> 1/1 recovery -> healthy ---
{
  const t0 = 1_800_000_000;
  const saved = {
    adaptive_rate: {current: 0.68, ceiling: 6, limit: 0.68, limitAt: t0 - 1800, limitSetAt: t0 - 1800, lastChange: t0 - 1800},
  };
  // Epizóda 1: zrelá relácia (stat.ok > 0) vyprší o 07:06:10
  const replies1 = [OK(), EXPIRED];
  const w = makeWorld(() => replies1.shift(), {startAt: t0, saved});
  const col1 = new TipsportCollector(w.d);
  assert.equal(col1.rate, 0.68);
  assert.equal((await col1.runDiscovery()).outcome, 'ok');
  assert.equal(col1.stat.ok, 1);
  w.at += 28800; // 8 hodín zdravého behu
  const expiredAt = w.at;
  const rExp = await col1.runDetail('8424987');
  assert.equal(rExp.outcome, 'session_expired');
  assert.equal(col1.exit, 'session');
  assert.equal(col1.freshSessionRetry, false);
  assert.equal(w.blocks().length, 0);
  assert.equal(w.saved.last_session_expired.received_at, expiredAt);
  assert.equal(col1.rate, 0.68, 'vypršanie relácie nesmie znížiť AdaptiveRate tempo');

  // Epizóda 2 (+7 s, 07:06:17): čerstvá karta (stat.ok === 0) dostane 401 SESSION_DOES_NOT_EXIST na 1. API volaní
  w.at += 7;
  const retryAt = w.at;
  const col2 = new TipsportCollector({...w.d, evalAsync: async () => { w.sent++; return EXPIRED; }});
  assert.equal(col2.stat.ok, 0);
  const rFresh = await col2.runDiscovery();
  assert.equal(rFresh.outcome, 'session_expired', 'prvé 401 SESSION_DOES_NOT_EXIST po expirácii má 1 čisté opakovanie');
  assert.equal(rFresh.freshRetry, true);
  assert.equal(col2.exit, 'session');
  assert.equal(col2.freshSessionRetry, true);
  assert.equal(col2.blocked(), false, '1/1 obnova nesmie zablokovať zdroj');
  assert.equal(w.blocks().length, 0, '1/1 obnova nesmie poslať /__surebet_blocked');
  assert.equal(w.saved.last_denial, undefined);
  assert.deepEqual(w.saved.session_rotation_retry, {
    for_expired_at: expiredAt,
    used_at: retryAt,
    operation: 'discovery',
    cf_ray: 'a65e1520a92446d5-BTS',
  });
  assert.equal(col2.rate, 0.68, '1/1 obnova nesmie zrezať AdaptiveRate tempo');

  // Epizóda 3 (+10 s): čistá náhradná karta dostane 200 OK a pokračuje plynulo bez zásahu operátora
  w.at += 10;
  const col3 = new TipsportCollector({...w.d, evalAsync: async () => { w.sent++; return OK(); }});
  const rOk = await col3.runDiscovery();
  assert.equal(rOk.outcome, 'ok');
  assert.equal(col3.stat.ok, 1);
  assert.equal(w.blocks().length, 0);
  assert.equal(col3.rate, 0.68);
}

// --- (b1) 2nd consecutive fresh-tab 401 SESSION_DOES_NOT_EXIST trips immediate fail-closed ACCESS-STOP (even across restart) ---
{
  const t0 = 1_800_100_000;
  const w = makeWorld(() => OK(), {startAt: t0});
  const col1 = new TipsportCollector(w.d);
  assert.equal((await col1.runDiscovery()).outcome, 'ok');
  w.at += 900;
  const expAt = w.at;
  const col1Exp = new TipsportCollector({
    ...w.d,
    evalAsync: async () => { w.sent++; return EXPIRED; },
  });
  col1Exp.stat.ok = 5;
  assert.equal((await col1Exp.runDetail('8424987')).outcome, 'session_expired');
  assert.equal(w.saved.last_session_expired.received_at, expAt);

  // Epizóda 2 (+7 s): spotrebuje povolené 1/1 opakovanie
  w.at += 7;
  const col2 = new TipsportCollector({...w.d, evalAsync: async () => { w.sent++; return EXPIRED; }});
  assert.equal((await col2.runDiscovery()).outcome, 'session_expired');
  assert.equal(w.blocks().length, 0);

  // Simulácia reštartu procesu: čerstvý JSON clone tipsport-state.json z disku
  const diskSnapshot = JSON.parse(JSON.stringify(w.saved));
  w.at += 12;
  const wRestart = makeWorld(() => EXPIRED, {startAt: w.at, saved: diskSnapshot});
  const col3 = new TipsportCollector(wRestart.d);
  assert.equal((await col3.runDiscovery()).outcome, 'denied', '2. po sebe idúce čerstvé 401 musí zablokovať fail-closed');
  assert.equal(wRestart.blocks().length, 1, 'musí odísť presne 1 /__surebet_blocked');
  assert.equal(wRestart.blocks()[0].data.status, 401);
  assert.deepEqual([wRestart.saved.last_denial.status, wRestart.saved.last_denial.error_code], [401, 'SESSION_DOES_NOT_EXIST']);
  assert.ok(col3.blocked() && col3.blockedUntil >= wRestart.at + 1800);
  // Žiadna ďalšia požiadavka po zákaze
  assert.equal((await col3.runDetail('8424987')).outcome, 'no_request');
  assert.equal(wRestart.sent, 1);
}

// --- (b2) Anti-loop 600s cooldown blocks flapping 1-OK episodes; clean reset after >=600s healthy operation ---
{
  const t0 = 1_800_200_000;
  const w = makeWorld(() => EXPIRED, {
    startAt: t0,
    saved: {
      last_session_expired: {received_at: t0 - 10, operation: 'detail'},
      session_rotation_retry: {for_expired_at: t0 - 50, used_at: t0 - 40, operation: 'discovery'},
    },
  });
  // Aj keď je last_session_expired novšia než for_expired_at, 40 s < 600 s cooldown -> fail-closed!
  const colFlap = new TipsportCollector(w.d);
  assert.equal((await colFlap.runDiscovery()).outcome, 'denied', 'flapping v 600 s cooldowne musí zablokovať fail-closed');
  assert.equal(w.blocks().length, 1);

  // Po >= 600 s zdravej prevádzky nové vypršanie opäť získa čistý 1/1 pokus
  const tHealthy = t0 + FRESH_SESSION_RETRY_COOLDOWN_SEC + 60;
  const wLater = makeWorld(() => EXPIRED, {
    startAt: tHealthy,
    saved: {
      last_session_expired: {received_at: tHealthy - 7, operation: 'detail'},
      session_rotation_retry: {for_expired_at: t0 - 50, used_at: t0 - 40, operation: 'discovery'},
    },
  });
  const colLater = new TipsportCollector(wLater.d);
  assert.equal((await colLater.runDiscovery()).outcome, 'session_expired', 'po >=600 s má nová expirácia opäť 1/1 pokus');
  assert.equal(wLater.blocks().length, 0);
}

// --- (b3) Cold start, stale expiry (>180s), backwards clock, and corrupt persisted retry record ALL fail closed ---
{
  const t0 = 1_800_300_000;
  for (const [label, saved] of [
    ['cold_start', {}],
    ['stale_expiry', {last_session_expired: {received_at: t0 - (FRESH_SESSION_EXPIRED_WINDOW_SEC + 1), operation: 'detail'}}],
    ['backwards_expiry_clock', {last_session_expired: {received_at: t0 + 5, operation: 'detail'}}],
    ['backwards_retry_clock', {
      last_session_expired: {received_at: t0 - 5, operation: 'detail'},
      session_rotation_retry: {for_expired_at: t0 - 1000, used_at: t0 + 10, operation: 'discovery'},
    }],
    ['corrupt_retry_string', {
      last_session_expired: {received_at: t0 - 5, operation: 'detail'},
      session_rotation_retry: 'corrupt',
    }],
    ['corrupt_retry_missing_fields', {
      last_session_expired: {received_at: t0 - 5, operation: 'detail'},
      session_rotation_retry: {used_at: 'NaN'},
    }],
  ]) {
    const w = makeWorld(() => EXPIRED, {startAt: t0, saved});
    const col = new TipsportCollector(w.d);
    assert.equal((await col.runDiscovery()).outcome, 'denied', `${label}: musí okamžite zlyhať fail-closed`);
    assert.equal(w.blocks().length, 1, `${label}: musí poslať /__surebet_blocked`);
    assert.ok(col.blocked(), `${label}: kolektor musí ostať zablokovaný`);
  }
}

// --- (b4) Concurrent in-flight worker on Episode 2 shares dying session; post-exit sequential call fails closed ---
{
  const t0 = 1_800_400_000;
  const gates = [];
  const w = makeWorld(() => new Promise(res => gates.push(res)), {
    startAt: t0,
    saved: {last_session_expired: {received_at: t0 - 5, operation: 'detail'}},
  });
  const col = new TipsportCollector(w.d);
  const p1 = col.runDetail('101');
  const p2 = col.runDetail('102');
  assert.equal(gates.length, 2);
  w.at += 0.2;
  gates[0](EXPIRED);
  const r1 = await p1;
  assert.equal(r1.outcome, 'session_expired');
  assert.equal(r1.freshRetry, true);
  // Súbežný worker p2 odštartoval pred used_at -> patrí tej istej umierajúcej karte, nespustí falošný ACCESS-STOP
  w.at += 0.1;
  gates[1](EXPIRED);
  const r2 = await p2;
  assert.equal(r2.outcome, 'session_expired');
  assert.equal(w.blocks().length, 0);

  // Nová požiadavka začatá PO used_at na tom istom kolektore už NIE je súbežná -> okamžitý fail-closed zákaz!
  w.at += 1.0;
  const p3 = col.runDetail('103');
  gates[2](EXPIRED);
  const r3 = await p3;
  assert.equal(r3.outcome, 'denied', 'požiadavka začatá po vyčerpaní 1/1 obnovy musí zablokovať');
  assert.equal(w.blocks().length, 1);
}

// --- (c) Non-SESSION_DOES_NOT_EXIST 401 / 403 / 407 / challenge / redirect / HTML / non-app 429 STILL trip immediate ACCESS-STOP on 1st hit even right after expiry ---
{
  const t0 = 1_800_500_000;
  const cases = [
    ['401_no_code', {s: 401, http_status: 401, retry: null, content_type: 'application/json', error_code: null}, 401],
    ['401_unauthorized', {s: 401, http_status: 401, retry: null, content_type: 'application/json', error_code: 'UNAUTHORIZED'}, 401],
    ['401_html', {s: 401, http_status: 401, retry: null, content_type: 'text/html', error_code: null}, 401],
    ['403_even_with_code', {s: 403, http_status: 403, retry: null, content_type: 'application/json', error_code: 'SESSION_DOES_NOT_EXIST'}, 403],
    ['407_proxy_auth', {s: 407, http_status: 407, retry: null, content_type: 'text/html', error_code: null}, 407],
    ['cf_challenge', {s: 'challenge', http_status: 403, retry: null, content_type: 'text/html', cf_ray: 'a65e1520a92446d5-BTS'}, 'challenge'],
    ['redirect', {s: 'redirect'}, 'redirect'],
    ['http200_html', {s: 200, t: '<!doctype html><title>Just a moment...</title>', retry: null}, 'challenge'],
    ['429_generic', {s: 429, http_status: 429, retry: '120', content_type: 'application/json', error_code: null}, 429],
  ];
  for (const [label, reply, expectedStatus] of cases) {
    // Dokonca aj keď tesne predtým (pred 5 s) vypršala zdravá relácia!
    const w = makeWorld(() => ({...reply}), {
      startAt: t0,
      saved: {last_session_expired: {received_at: t0 - 5, operation: 'detail'}},
    });
    const col = new TipsportCollector(w.d);
    const r = await col.runDiscovery();
    assert.equal(r.outcome, 'denied', `${label}: musí okamžite zastaviť fail-closed na 1. zásah`);
    assert.equal(w.blocks().length, 1, `${label}: musí poslať /__surebet_blocked`);
    assert.equal(w.blocks()[0].data.status, expectedStatus, `${label}: očakávaný status blokácie`);
    assert.ok(col.blocked(), `${label}: kolektor musí ostať zablokovaný`);
    assert.equal((await col.runDetail('8424987')).outcome, 'no_request', `${label}: žiadna ďalšia požiadavka`);
    assert.equal(w.sent, 1);
  }
}

console.log('tipsport-session-recovery: všetky R24 regresné testy 1/1 obnovy aj fail-closed 401/403/407/challenge prešli');
