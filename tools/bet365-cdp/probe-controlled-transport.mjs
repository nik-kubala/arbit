// Smoke: dva loopback prijímače, samostatný Chrome a dočasný profil. Žiadny bookmaker.
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {Session, Tab, newWindowTab, version, listTabs} from './cdp.mjs';
import {ResourceLedger} from './resource-ledger.mjs';
import {admitType, createBudgetPermit} from './browser-budget.mjs';
import {attachProxyAuth} from './proxy.mjs';

const sleep = ms => new Promise(r => setTimeout(r, ms));
const listen = async server => { server.listen(0, '127.0.0.1'); await once(server, 'listening'); return server.address().port; };
const received = [], foreign = [];
const other = http.createServer((req, res) => { foreign.push(req.url); res.end('subframe'); });
const otherPort = await listen(other);
const server = http.createServer((req, res) => {
  received.push(req.url);
  if (req.url === '/') {
    res.setHeader('content-type', 'text/html');
    res.end(`<script>window.ran=true;new Worker('/dedicated.js');new SharedWorker('/shared.js');navigator.serviceWorker.register('/service.js');new WebSocket('ws://'+location.host+'/socket');</script><iframe src="http://localhost:${otherPort}/frame"></iframe><img src="/image">`);
  } else if (req.url === '/redirect') { res.writeHead(302,{Location:'/after'});res.end(); }
  else { res.setHeader('content-type','application/json'); res.end('{"ok":true}'); }
});
server.on('upgrade',(req,s) => { received.push('upgrade:'+req.url);s.destroy(); });
const origin = `http://127.0.0.1:${await listen(server)}`;
const profile = await fs.mkdtemp(path.join(os.tmpdir(),'controlled-browser-'));
const chrome = spawn(process.argv[2] || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', ['--headless=new','--disable-background-networking','--no-first-run','--no-default-browser-check',
  ...(process.platform === 'darwin' ? ['--use-mock-keychain'] : []),
  '--remote-debugging-port=0',`--user-data-dir=${profile}`,'about:blank'], {stdio:'ignore'});
const exited=once(chrome,'exit');
try {
  let port;
  for(let i=0;i<100&&!port;i++){try {port=Number((await fs.readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0]);}catch{await sleep(100);}}
  assert.ok(port,'samostatný Chrome má vlastný CDP port');
  const base=`http://127.0.0.1:${port}`;
  const t=await newWindowTab(base,false,null,{isolate:true}); assert.ok(t.browserContextId && t.browserSession);
  const tab=new Tab(await new Session(t.webSocketDebuggerUrl).open());
  const ledger=new ResourceLedger(); let open=true;
  const col={adaptive:{pace:async()=>open},blocked:()=>false};
  const permit=createBudgetPermit({col,lost:()=>!open,ledger});
  await tab.prepare({scripts:false});
  await attachProxyAuth(tab.s,null,permit,p=>admitType(p,ledger.mainFrameId)&&new URL(p.request.url).origin===origin);
  await ledger.attach(tab.s,{permit,origin});assert.ok(ledger.ready,ledger.incomplete);
  await tab.navigate(origin+'/');
  // Rokovanie o povolení posudzuje reálne HTTP štarty na prijímači, nie CDP udalosti.
  const fetchApi=()=>tab.evaluateAsync("fetch('/api').then(r=>r.text()).catch(()=>'blocked')",4000);
  assert.equal(await fetchApi(),'{"ok":true}');
  open=false;assert.equal(await fetchApi(),'blocked');await sleep(500);
  assert.deepEqual(received,['/','/api']);assert.deepEqual(foreign,[]);assert.equal(col.admitted,2);assert.equal(ledger.incomplete,null);
  open=true;await tab.navigate(origin+'/redirect').catch(()=>{});await sleep(300);
  assert.match(ledger.incomplete,/^main_document_status:302/);assert.deepEqual(received,['/','/api','/redirect']);assert.equal(col.admitted,3);
  t.browserSession.close();
  const browser=await new Session((await version(base)).webSocketDebuggerUrl).open();
  try { for(let i=0;i<40&&(await listTabs(base)).some(x=>x.id===t.id);i++)await sleep(50);
    assert.ok(!(await listTabs(base)).some(x=>x.id===t.id));assert.ok(!(await browser.send('Target.getBrowserContexts')).browserContextIds.includes(t.browserContextId));
  } finally { browser.close(); tab.s.close(); }
  console.log('localhost: 3 grants = 3 receiver requests; closed budget: 0; workers, WS upgrades, foreign iframe and redirect target: 0; context disposed');
} finally { chrome.kill();await exited;server.closeAllConnections();server.close();other.closeAllConnections();other.close();await fs.rm(profile,{recursive:true,force:true,maxRetries:3}); }
