// Pomocný proces tests_gateway_wave: CDP odpoveď pochádza výhradne zo stdin, HTTP len na localhost.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {TipsportCollector} from './tipsport.mjs';
import {loadBookmakerConfig} from './bookmaker-config.mjs';
import {gatewayVerification} from './tipsport-gateway.mjs';

const port = Number(process.argv[2]);
assert.ok(Number.isInteger(port) && port > 0 && port <= 65535);
const detail = readFileSync(0, 'utf8');
const api = (path, opts = {}) => fetch(`http://127.0.0.1:${port}${path}`, {...opts, redirect: 'error', headers: {'X-Ingest-Token': 'offline-test', ...opts.headers}});
const plan = await (await api('/api/ingest-wanted')).json();
const verify = await (await api('/api/ingest-verify')).json();
const req = verify.by_site.tipsport[0];
assert.ok(req.request_id && req.force_fresh);
let requests = 0, replied = false;
const ack = gatewayVerification(api);
const d = {now: () => Date.now()/1000, plan: () => plan, verify: () => verify, cfg: {},
  bookConfig: loadBookmakerConfig({configPath: 'surebet/bookmakers/tipsport/bookmakers.offline.json'}).bookmakers.tipsport,
  off: () => false, load: () => ({}), save() {}, say() {}, sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
  upload: async () => { throw Error('C4 nesmie spoliehať na bežnú frontu'); },
  evalAsync: async expr => {
    assert.ok(expr.includes(`/matches/${req.fixture_id}?fromResults=false`));
    ++requests;
    return JSON.stringify({s: 200, t: detail});
  }, ...ack,
  verifyResult: async (...args) => { replied = await ack.verifyResult(...args); return replied; }};
const collector = new TipsportCollector(d);
await collector.step();
assert.equal(requests, 1);
assert.ok(replied, 'Gateway nedostala odpoveď C4');
