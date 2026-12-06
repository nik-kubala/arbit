// Jednorazový offline dôkaz (nie produkčný kód): natívny transport + zberač -> upload položky
// v tvare brány (url/host/captured_at/body/data) -> JSONL pre python test kontraktu.
// Spustenie: node tools/bet365-cdp/verify-native-e2e.mjs > /tmp/native-items.jsonl
import http from 'node:http';
import {createNativeTransport} from './tipsport-native.mjs';
import {TipsportCollector, LIST_PATH} from './tipsport.mjs';

const FUTURE = new Date(Date.now() + 86400e3).toISOString();
const v2page = () => ({pagination: {page: 1, nextPage: false, limit: 3000, offset: 0},
  offerSuperSports: [{id: {superSportId: 20}, name: 'Hádzaná', matchesTotalCount: 1,
    tabs: [{matchView: '20', subTabs: [], offerCompetitionAnnuals: [{name: 'Liga', matches: [
      {id: 8424987, nameFull: 'A - B', dateClosed: FUTURE, inLive: false, superSportId: 20, competitionId: 100,
       competitionAnnualId: 6010, participantHome: 'A', participantVisiting: 'B', url: '/x', countEventTables: 1,
       oppRows: []}]}]}]}]});
const detail = () => ({match: {id: 8424987, inLive: false, nameFull: 'A - B', dateClosed: FUTURE, superSportId: 20,
  competitionId: 100, participantHome: 'A', participantVisiting: 'B',
  eventTables: [{id: 't1', name: 'Výsledok zápasu', boxes: [{id: 'b1', name: null,
    cells: [{id: 1001, eventId: 5001, odd: 1.9, active: true, oppNumber: '1'},
            {id: 1002, eventId: 5001, odd: 3.4, active: true, oppNumber: '2'}]}]}],
  eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: ['t1']}]}});

const srv = http.createServer((req, res) => {
  const body = req.url.includes('/matches/') ? detail() : v2page();
  res.writeHead(200, {'Content-Type': 'application/json'});
  res.end(JSON.stringify(body));
});
await new Promise(r => srv.listen(0, '127.0.0.1', r));
const origin = `http://127.0.0.1:${srv.address().port}`;

let at = Date.now() / 1000;
const items = [];
const d = {now: () => at, sleep: async ms => { at += ms / 1000; }, plan: () => ({disabled: []}),
  off: () => false, load: () => ({}), save: () => {}, cfg: {},
  bookConfig: {effective_ceiling_rps: 10, initial_rps: 10, workers: 1, technical_max_rps: 10},
  nativeTransport: createNativeTransport({origin}),
  upload: async item => {
    // Brána dopĺňa host z URL položky (gateway._route) – reprodukujeme presne ten istý krok.
    items.push({url: item.url, host: new URL(item.url).hostname, body: item.body, data: item.data,
      captured_at: item.captured_at});
  }};
const col = new TipsportCollector(d);
await col.runDiscovery();
await col.runDetail('8424987');
await col.runView('20', [20]);
for (const item of items) {
  if (item.url.includes('__surebet')) continue;   // stavové hlásenia, nie kurzy
  console.log(JSON.stringify(item));
}
srv.closeAllConnections(); srv.close();
