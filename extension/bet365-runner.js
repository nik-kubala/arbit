// Jedna vlastná karta bežného webu. Nikdy sa nekliká na kurz/tiket/účet.
(() => {
  const STOP = new Set('fc fk sk cf cfc ac afc bc as mfk msk ofk tj sc sv ssc us ud cd sd ca rc rcd calcio club team de la'.split(' '));
  const nameKey = s => String(s||'').normalize('NFKD').replace(/[^\x00-\x7F]/g,'').toLowerCase().replace(/[^a-z0-9 ]/g,' ').split(/\s+/).filter(x=>x&&!STOP.has(x)).sort().join(' ');
  const safeTarget = t => t && /^\d+$/.test(t.event_id) && typeof t.home_key==='string' && !!t.home_key
    && typeof t.away_key==='string' && !!t.away_key && typeof t.date_label==='string'
    && Number.isFinite(t.start) && Array.isArray(t.markets);
  // Tenis: adresa potrebuje aj číslo súťaže (C…); obe čísla len z číslic.
  const route = (t, phase) => t.sport==='tennis'&&/^\d{1,12}$/.test(t.comp||'')
    ? 'https://www.365365104.com/#/AC/B13/C'+t.comp+'/D8/E'+t.event_id+'/F8/I0/'
    : t.sport==='volleyball'&&/^\d{1,12}$/.test(t.comp||'')
    ? 'https://www.365365104.com/#/AC/B91/C'+t.comp+'/D19/E'+t.event_id+'/F19/'
    : 'https://www.365365104.com/#/AC/B1/C1/D8/E'+t.event_id+'/F3/I'+(phase==='asian'?'3':'1')+'/';
  // Zoznamy zápasov (1/X/2 celej oblasti/ligy): adresa iba z čísel v pláne, nikdy z ľubovoľného textu servera.
  const listOk = id => typeof id==='string' && /^[JET]\d{1,12}$/.test(id);
  // T<číslo> = tenisový okruh (ATP, WTA, Challenger, ITF…), víťaz zápasu na najbližších 24 h.
  const listRoute = (id, period) => id[0]==='T' ? 'https://www.365365104.com/#/AC/B13/C1/D1002/G83/J'+id.slice(1)+'/Q1/F%5E24/' : 'https://www.365365104.com/#/AC/B1/C1/D1002/'+(id[0]==='E'?'E'+id.slice(1)+'/G40/':'G40/J'+id.slice(1)+'/Q1/F%5E'+period+'/');
  const listKey = url => {
    let u,h;try{u=new URL(url);h=decodeURIComponent(u.hash.slice(1));}catch(_){return null;}
    if(u.protocol!=='https:'||!['www.365365104.com','365365104.com','www.bet365.com','bet365.com'].includes(u.hostname))return null;
    let m=/^\/AC\/B1\/C1\/D1002\/G40\/J(\d{1,4})\/(?:I\d{1,3}\/)?Q1\/F\^(\d{1,5})\/$/.exec(h);
    if(m)return 'J'+m[1];
    m=/^\/AC\/B13\/C1\/D1002\/G83\/J(\d{1,4})\/(?:I\d{1,3}\/)?Q1\/F\^(\d{1,5})\/$/.exec(h);
    if(m)return 'T'+m[1];
    m=/^\/AC\/B1\/C1\/D1002\/E(\d{1,12})\/G40\/$/.exec(h);
    return m?'E'+m[1]:null;
  };
  const matchesRoute = (actual, expected) => typeof actual==='string' && actual.startsWith(expected) && /^(?:[PH]\d+\/)*$/.test(actual.slice(expected.length));
  const fresh = (p,n) => p?.bet365?.enabled===true && p.bet365.version===2 && Number.isFinite(p.at) && p.at>0 && n-p.at<=60 && p.at<=n+2;
  class Runner {
    constructor(api, getPlan, now=()=>Date.now()/1000) {
      this.api=api;this.getPlan=getPlan;this.now=now;this.s={active:false,reason:'Zastavené',done:0,skipped:0};
      this.visited=new Map();this.listVisited=new Map();this.verifyTried=new Map();this.busy=false;this.ready=false;this.traceKey='';this.tracePending=Promise.resolve();
    }
    status(){return {...this.s,target:this.s.target?{home:this.s.target.home,away:this.s.target.away,event_id:this.s.target.event_id}:null,total:(this.getPlan().bet365?.targets||[]).length,lists:this.lists().length};}
    lists(){const l=this.getPlan().bet365?.lists;return Array.isArray(l)?[...new Set(l.filter(listOk))].slice(0,40):[];}
    listPeriod(){const p=this.getPlan().bet365?.list_period;return Number.isInteger(p)&&p>0&&p<100000?p:2002;}
    listSec(){const v=Number(this.getPlan().bet365?.list_sec);return Number.isFinite(v)?Math.min(3600,Math.max(30,v)):120;}
    same(actual){return this.s.phase==='list'?(!!this.s.target?.list&&listKey(actual)===this.s.target.list):matchesRoute(actual,this.s.url);}
    async save(){
      await this.api.storage.session.set({bet365Runner:this.s});
      const row={at:this.now(),active:!!this.s.active,reason:this.s.reason||'',phase:this.s.phase||'',
        event_id:this.s.target?.event_id||this.s.target?.list||'',done:this.s.done||0,skipped:this.s.skipped||0,
        observed:!!this.s.observed,hidden:!!this.s.hidden};
      const key=JSON.stringify({...row,at:0});
      if(key===this.traceKey)return;this.traceKey=key;
      // Iba stav a verejné ID; žiadne URL, tokeny, cookies ani surový DOM.
      this.tracePending=this.tracePending.then(async()=>{
        const {bet365Trace=[]}=await this.api.storage.local.get('bet365Trace');
        await this.api.storage.local.set({bet365Trace:[...bet365Trace.slice(-79),row]});
      }).catch(()=>{});await this.tracePending;
    }
    async restore(){
      const v=await this.api.storage.session.get('bet365Runner');
      if(v.bet365Runner){
        this.s={...v.bet365Runner};
        if(this.s.active){
          const {collect=true}=await this.api.storage.local.get('collect');
          let tab;try{tab=await this.api.tabs.get(this.s.tabId);}catch(_){}
          // Obnoviť len už schválenú kartu tej istej relácie. Nikdy nové okno.
          if(!collect||!tab||!this.same(tab.url)){
            this.s.active=false;this.s.reason='Obnova zastavená: karta alebo zber sa zmenili';
          }else{
            this.s.reason='Obnovené po uspaní pozadia; čakám na čerstvý plán';
            this.s.entered=this.now();this.s.readyAt=0;this.s.observed=false;
          }
        }
      }
      this.ready=true;await this.save();
    }
    visit(sender){if(sender.tab?.id!==this.s.tabId)return null;return {...this.s,target:this.s.target};}
    // 10. 11.: stránka sa nenačítala -> automat sa nezastaví natrvalo, ale počká 5 min a skúsi ďalší cieľ (max. 6× po sebe,
    // potom STOP). Blokácia/overenie stránky (msg.blocked) ostáva okamžitý STOP – tú neobchádzame.
    async pause(reason){
      this.s.fails=(this.s.fails||0)+1;
      if(this.s.fails<3){   // jedna nenačítaná stránka = vynechať cieľ a ísť ďalej; pauza až po 3 po sebe
        this.s.skipped++;if(this.s.target){if(this.s.target.list)this.listVisited.set(this.s.target.list,this.now());else this.visited.set(this.s.target.event_id,this.now());}
        this.s.target=null;this.s.retried=false;this.s.waitReload=false;this.s.reason=reason+'; vynechávam';return await this.next();
      }
      this.s.fails=0;this.s.pauses=(this.s.pauses||0)+1;
      if(this.s.pauses>6)return await this.stop(reason+'; ani po 6 pokusoch – skontroluj kartu');
      this.s.pauseUntil=this.now()+300;this.s.reason=reason+'; skúsim znova o 5 min (pokus '+this.s.pauses+'/6)';
      await this.save();return this.status();
    }
    // manual=true: zastavené človekom, blokáciou alebo chybou -> automat sa sám nespustí. Po zatvorení karty / štarte rozšírenia áno.
    async stop(reason='Zastavené používateľom',manual=true){this.s.active=false;this.s.reason=reason;this.s.manual=manual;await this.save();return this.status();}
    // 10. 11.: bez klikania – keď je otvorená karta Bet365, zber zapnutý a plán čerstvý, automat sa spustí sám (raz za 15 s skúsi).
    async auto(){
      if(this.s.manual||this.now()-(this.lastAuto||0)<15)return;this.lastAuto=this.now();
      const {collect=true}=await this.api.storage.local.get('collect');
      if(!collect||!fresh(this.getPlan(),this.now()))return;
      let ok=false;
      if(Number.isInteger(this.s.tabId)){try{const t=await this.api.tabs.get(this.s.tabId);ok=/^https:\/\/(?:www\.)?(?:365365104\.com|bet365\.com)\//.test(t.url||'');if(ok)this.s.url=t.url;}catch(_){}}
      if(!ok&&!(await this.adopt()))return;
      try{await this.start();}catch(_){}
    }
    // 10. 11.: zatvorená karta automatu -> prevziať inú otvorenú kartu Bet365 (používateľ ju otvoril sám), nie STOP.
    async adopt(){
      let ts=[];try{ts=await this.api.tabs.query({url:['https://www.365365104.com/*','https://365365104.com/*','https://www.bet365.com/*','https://bet365.com/*']});}catch(_){}
      const t=(ts||[]).find(x=>Number.isInteger(x.id)&&x.id!==this.s.tabId);
      if(!t)return false;
      this.s.tabId=t.id;this.s.url=t.url;this.s.target=null;this.s.hidden=false;this.s.reason='Pôvodná karta zatvorená; pokračujem v inej karte Bet365';
      await this.save();return true;
    }
    async useTab(tabId){
      const tab=await this.api.tabs.get(tabId);
      if(!/^https:\/\/(?:www\.)?(?:365365104\.com|bet365\.com)\//.test(tab.url||''))throw Error('Vyber otvorenú kartu Bet365');
      await this.stop('Prepínam na vybranú kartu');
      this.s.tabId=tab.id;this.s.url=tab.url;
      return this.start();
    }
    async start(){
      if(!this.ready)throw Error('Rozšírenie sa pripravuje');
      if(this.s.active)return this.status();
      const {collect=true}=await this.api.storage.local.get('collect');
      if(!collect)throw Error('Najprv zapni zber kurzov');
      if(!fresh(this.getPlan(),this.now()))throw Error('Chýba čerstvý plán servera pre Bet365 automat');
      this.s={active:true,reason:'Pripravujem kartu',done:0,skipped:0,tabId:this.s.tabId,url:this.s.url,generation:(this.s.generation||0)};this.visited.clear();
      try {await this.next();}catch(e){await this.stop('Nepodarilo sa otvoriť kartu');throw e;}
      return this.status();
    }
    // Overenie tipu pred odoslaním: server pošle zápas ako prednostný cieľ (verify_at = čas žiadosti, platí 60 s).
    verifies(){const v=this.getPlan().bet365?.verify;return (Array.isArray(v)?v:[]).filter(t=>safeTarget(t)&&Number.isFinite(t.verify_at)&&this.now()-t.verify_at<=60&&t.start>this.now()).slice(0,10);}
    pendingVerify(){return this.verifies().find(t=>(this.visited.get(t.event_id)||0)<t.verify_at&&(this.verifyTried.get(t.event_id)||0)<t.verify_at);}
    candidates(){return [...this.verifies(),...(this.getPlan().bet365?.targets||[]).filter(t=>safeTarget(t)&&t.start>this.now()&&t.start<=this.now()+168*3600)];}
    async next(){
      const v=this.pendingVerify();
      if(v){   // tip čaká na odoslanie -> tento zápas hneď teraz
        this.verifyTried.set(v.event_id,this.now());this.s.verifies=(this.s.verifies||0)+1;
        this.s.target=v;this.s.phase=v.markets.some(k=>!k.startsWith('ah_'))?'main':'asian';
        return await this.navigate();
      }
      const candidates=this.candidates();
      // Návštevy sú férové v rámci priority. Horúce trhy sa obnovujú pred vzdialenými.
      const due=candidates.filter(t=>this.now()-(this.visited.get(t.event_id)||0)>=90);
      due.sort((a,b)=>(this.s.done%4===3?0:(a.priority??2)-(b.priority??2))||(this.visited.get(a.event_id)||0)-(this.visited.get(b.event_id)||0)||(a.priority??2)-(b.priority??2)||a.start-b.start||a.event_id.localeCompare(b.event_id));
      // Zoznamy (1/X/2 pre celú oblasť) sa striedajú s detailmi, aby jedno nezdržalo druhé.
      const lists=this.lists(),sec=this.listSec();
      const dueLists=lists.filter(id=>this.now()-(this.listVisited.get(id)||0)>=sec).sort((a,b)=>(this.listVisited.get(a)||0)-(this.listVisited.get(b)||0));
      if(dueLists.length&&(!due.length||this.s.lastKind!=='list')){
        this.s.target={list:dueLists[0],event_id:'',home:'Zoznam '+dueLists[0],away:'',markets:[]};this.s.phase='list';
        return await this.navigate();
      }
      if(!due.length){this.s.target=null;this.s.reason=candidates.length||lists.length?'Čakám na ďalšie kolo':'Čerstvé PS alebo žiadne ciele';await this.save();return;}
      this.s.target=due[0];this.s.phase=this.s.target.markets.some(k=>!k.startsWith('ah_'))?'main':'asian';
      await this.navigate();
    }
    // 10. 11. (používateľ: detaily majú ísť aj v minimalizovanom okne): karta automatu sa cez chrome.debugger správa ako
    // zobrazená a aktívna (rovnaké ako „Emulate a focused page“ v DevTools). Len vykresľovanie vo vlastnom Chrome –
    // žiadne požiadavky navyše, žiadne obchádzanie overenia/blokácie Bet365 (tie automat ďalej zastavia).
    async keepAwake(){
      const d=this.api.debugger,id=this.s.tabId;
      if(!d||!Number.isInteger(id)||this.awake===id)return;
      try{
        await d.attach({tabId:id},'1.3').catch(e=>{if(!/already attached/i.test(String(e&&e.message)))throw e;});
        await d.sendCommand({tabId:id},'Emulation.setFocusEmulationEnabled',{enabled:true});
        await d.sendCommand({tabId:id},'Page.enable',{}).catch(()=>{});
        await d.sendCommand({tabId:id},'Page.setWebLifecycleState',{state:'active'}).catch(()=>{});
        this.awake=id;
        if(!this.awakeHook&&d.onDetach){this.awakeHook=true;d.onDetach.addListener(src=>{if(src&&src.tabId===this.awake)this.awake=null;});}
      }catch(_){this.awake=null;}
    }
    async navigate(){
      this.s.generation++;this.s.entered=this.now();this.s.retried=false;this.s.planWait=0;this.s.readyAt=0;this.s.matched=false;this.s.matchedAt=0;this.s.observed=false;this.s.mismatch=false;this.s.unavailable=false;this.s.hidden=false;this.s.reason='Načítavam '+this.s.phase+(this.s.lastSkip?' · naposledy vynechané: '+this.s.lastSkip:'');
      const url=this.s.phase==='list'?listRoute(this.s.target.list,this.listPeriod()):route(this.s.target,this.s.phase);this.s.listRows=0;
      if(this.s.tabId!=null){
        let tab;try{tab=await this.api.tabs.get(this.s.tabId);}catch(_){this.s.tabId=null;}
        if(tab && this.s.url && !(matchesRoute(tab.url,this.s.url)||(listKey(this.s.url)&&listKey(tab.url)===listKey(this.s.url)))) return this.stop('Karta bola ručne zmenená; automat sa zastavil');
      }
      if(this.s.tabId==null){this.s.waitReload=false;const w=await this.api.windows.create({url,focused:false,type:'normal',width:1000,height:850});this.s.tabId=w.tabs[0].id;}
      else {this.s.waitReload=true;await this.api.tabs.update(this.s.tabId,{url});}
      await this.keepAwake();
      this.s.url=url;await this.save();
    }
    async page(msg,sender){
      if(this.s.waitReload||!this.s.active||sender.tab?.id!==this.s.tabId||msg.generation!==this.s.generation||!this.s.target||!this.same(sender.tab.url))return;
      if(msg.hidden===true){if(!this.s.hidden){this.s.hidden=true;this.s.reason='Načítavam (okno je skryté)';await this.save();}return;}
      if(this.s.hidden){this.s.entered=this.now();this.s.hidden=false;}
      if(msg.blocked)return this.stop('Stránka žiada overenie alebo blokuje prístup; skontroluj kartu');
      if(msg.unavailable){this.s.unavailable=true;return;}
      if(this.s.phase==='list'){
        const l=msg.list;
        if(!l||l.id!==this.s.target.list)return;
        this.s.observed=true;this.s.matched=true;this.s.last_page_at=this.now();this.s.listRows=Number(l.rows)||0;
        // Hotové až keď sú rozbalené všetky ligy a stránka má riadky; potom ešte 2 s na odoslanie.
        if(l.rows>0&&!l.pending){if(!this.s.readyAt)this.s.readyAt=this.now();}else this.s.readyAt=0;
        return;
      }
      const d=msg.data,t=this.s.target;
      if(!d||d.event_id!==t.event_id)return;
      this.s.observed=true;
      // 10. 11.: plán má mená z iných stávkoviek (slovensky „Maledivy“, Bet365 „Maldives“) -> presná zhoda vynechávala
      // väčšinu reprezentačných zápasov. Stránku určuje ID v adrese (z PulseScore); stačí jedno sediace meno/slovo alebo čas.
      // O priradení kurzov k zápasu rozhoduje server (dátum + mená).
      const share=(a,b)=>{const x=new Set(String(a).split(' ').filter(w=>w.length>=4&&!/^\d+$/.test(w)));return String(b).split(' ').some(w=>x.has(w));};
      const hk=nameKey(d.home),ak=nameKey(d.away);
      const sameNames=hk===t.home_key&&ak===t.away_key, oneSide=hk===t.home_key||ak===t.away_key||share(hk,t.home_key)||share(ak,t.away_key);
      if(!(sameNames&&d.date_label===t.date_label)&&!oneSide&&d.date_label!==t.date_label){this.s.mismatch=true;return;}
      this.s.mismatch=false;
      this.s.matched=true;if(!this.s.matchedAt)this.s.matchedAt=this.now();this.s.last_page_at=this.now();
      const ready=(d.markets||[]).some(m=>this.s.phase==='asian'?m.key.startsWith('ah_'):m.key==='h2h');
      if(ready)this.s.readyAt=this.now();
    }
    async advance(){
      this.s.pauses=0;this.s.fails=0;      // stránka sa načítala -> počítadlá od nuly
      if(this.s.phase==='list'){this.listVisited.set(this.s.target.list,this.now());this.s.lastKind='list';this.s.lists_done=(this.s.lists_done||0)+1;this.s.done++;return await this.next();}
      if(this.s.phase==='main'&&this.s.target.markets.some(k=>k.startsWith('ah_'))){this.s.phase='asian';return this.navigate();}
      this.visited.set(this.s.target.event_id,this.now());this.s.lastKind='detail';this.s.done++;await this.next();
    }
    async tick(){
      if(!this.ready||this.busy)return;
      if(!this.s.active){this.busy=true;try{await this.auto();}catch(_){}finally{this.busy=false;}return;}
      this.busy=true;
      try{
        const {collect=true}=await this.api.storage.local.get('collect');
        if(!collect)return await this.stop('Zber bol vypnutý');
        if(!fresh(this.getPlan(),this.now())){if(!this.s.planWait)this.s.planWait=this.now();this.s.reason='Čakám na čerstvý plán servera';await this.save();return;}
        // Počas čakania na plán stránka neplynie: po návrate plánu nový 20 s limit, inak okamžitý falošný STOP „Detail sa nenačítal“.
        if(this.s.planWait){this.s.planWait=0;this.s.entered=this.now();}
        if(this.s.target&&(this.s.target.list?!this.lists().includes(this.s.target.list):!this.candidates().some(t=>t.event_id===this.s.target.event_id))){if(!this.s.target.list)this.visited.set(this.s.target.event_id,this.now());this.s.target=null;}
        if(this.s.pauseUntil){
          if(this.now()<this.s.pauseUntil)return;
          this.s.pauseUntil=0;this.s.skipped++;
          if(this.s.target){if(this.s.target.list)this.listVisited.set(this.s.target.list,this.now());else this.visited.set(this.s.target.event_id,this.now());}
          this.s.target=null;this.s.retried=false;this.s.waitReload=false;return await this.next();
        }
        if(this.s.target&&!this.s.target.verify_at&&this.pendingVerify()){this.s.target=null;this.s.lastSkip='';}   // prednosť má overenie tipu
        if(!this.s.target)return await this.next();
        let tab;try{tab=await this.api.tabs.get(this.s.tabId);}catch(_){if(await this.adopt())return await this.next();return await this.stop('Karta bola zatvorená',false);}
        if(tab.status==='loading'){if(this.now()-this.s.entered>=30)return await this.pause('Načítanie stránky prekročilo 30 s');return;}
        if(!this.same(tab.url)){if(this.now()-this.s.entered<5)return;return await this.stop('Karta bola ručne zmenená; automat sa zastavil');}
        if(this.s.waitReload){this.s.waitReload=false;this.s.entered=this.now();this.s.readyAt=0;this.s.matched=false;this.s.observed=false;this.s.mismatch=false;await this.api.tabs.reload(this.s.tabId);await this.save();return;}
        if(this.s.hidden){
          // skryté okno, v ktorom sa stránka nenačítala: najviac 10 s, potom ďalší cieľ (predtým čakalo bez limitu – minúty)
          if(this.now()-this.s.entered>=10){
            // Skryté okno: detail sa často nevykreslí (zoznamy áno). Len vynechať – bez reloadu, bez pauzy, aby zoznamy bežali ďalej.
            this.s.hidden=false;this.s.skipped++;this.s.hiddenSkips=(this.s.hiddenSkips||0)+1;
            if(this.s.target.list)this.listVisited.set(this.s.target.list,this.now());else this.visited.set(this.s.target.event_id,this.now());
            this.s.target=null;this.s.retried=false;this.s.waitReload=false;return await this.next();
          }
          this.s.reason='Načítavam (okno je skryté)';await this.save();return;}
        if(this.s.phase==='list'){
          // Zoznam nikdy nezastaví automat (okrem blokácie): nedostupný alebo nenačítaný sa vynechá do ďalšieho kola.
          const age=this.now()-this.s.entered,id=this.s.target.list;
          if(this.s.readyAt&&age>=2.5&&this.now()-this.s.readyAt>=1.5)return await this.advance();
          if((this.s.unavailable&&age>=2.5)||age>=30){
            if(this.s.listRows>0)return await this.advance();
            this.s.skipped++;this.s.lists_failed=(this.s.lists_failed||0)+1;this.listVisited.set(id,this.now());this.s.lastKind='list';
            this.s.reason='Zoznam '+id+(this.s.unavailable?' nie je dostupný (iné obdobie?)':' sa nenačítal')+'; vynechávam';this.s.target=null;await this.save();return await this.next();
          }
          return;
        }
        if((this.s.mismatch||this.s.unavailable)&&this.now()-this.s.entered>=2.5){this.s.skipped++;this.s.lastSkip=(this.s.unavailable?'stránka nedostupná':'iný zápas na stránke')+' ('+this.s.target.home+')';this.visited.set(this.s.target.event_id,this.now());this.s.target=null;return await this.next();}
        if(this.s.readyAt&&this.now()-this.s.entered>=2.5)return await this.advance();
        // Správny zápas, ale hľadaný trh na stránke nie je (napr. len štvrtinové čiary AH): nečakať 20 s, ísť ďalej.
        if(this.s.matched&&this.s.matchedAt&&this.now()-this.s.matchedAt>=6){this.s.empty=(this.s.empty||0)+1;this.s.lastSkip='bez hľadaného trhu '+this.s.phase+' ('+this.s.target.home+')';return await this.advance();}
        if(this.now()-this.s.entered>=20){
          if(!this.s.observed){
            // Jedno znovunačítanie na cieľ/sekciu, potom STOP (žiadne nekonečné retry).
            if(!this.s.retried){this.s.retried=true;this.s.waitReload=true;this.s.entered=this.now();this.s.reason='Detail sa nenačítal; skúšam ešte raz načítať';await this.save();return;}
            return await this.pause('Detail sa nenačítal ani po opakovanom načítaní');
          }
          this.s.skipped++;this.s.lastSkip='nenačítané do 20 s ('+this.s.target.home+')';return await this.advance();
        }
      }catch(_){await this.stop('Chyba karty; automat zastavený');}finally{this.busy=false;}
    }
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={Runner,nameKey,route,fresh,matchesRoute,listRoute,listKey,listOk};
  else self.Bet365Runner=Runner;
})();
