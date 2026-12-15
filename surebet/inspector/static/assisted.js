'use strict';
(() => {
  const rules = {
  "FortunaSK": {
    "online": "verified",
    "minutes": 10,
    "conditions": "Do 10 min od prijatia len pri aktivácii, nie LIVE ani Zatvorenie Príležitosti. Pred štartom skontrolovať dostupnosť; zákaz zneužitia. Telefonické storno nedoložené.",
    "cashout": "Len dohodou; nie počas dostupného storna.",
    "sources": [
      "https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6",
      "https://account.ifortuna.sk/library/legal/VOP_Fortuna_vz.1.pdf"
    ],
    "rank": 1
  },
  "NikeSK": {
    "online": "verified",
    "minutes": 5,
    "conditions": "Aplikácia do 5 min od uzavretia; bez LIVE, pred skutočným aj plánovaným štartom prvého tipu. Nezneužívať. SMS/MMS osobitne, telefonické storno webového tiketu nedoložené.",
    "cashout": "Ponuka nižšej výhry; prijatím zaniká pôvodná výhra aj prípadné vrátenie.",
    "sources": [
      "https://prod-static.nike.sk/nike/cms_uploads/7cf15d42_herny_plan_nike_2026.pdf",
      "https://prod-static.nike.sk/nike/cms_uploads/Zavazne_podmienky_2026_01_07_SVK.pdf"
    ],
    "rank": 2
  },
  "Tipos": {
    "online": "verified",
    "minutes": 1,
    "conditions": "Detail e-tiketu: štandard 60 s od uzavretia, zmeniteľný. Rozhoduje termín e-tiketu, najviac do konca príjmu (spravidla štart). Bez LIVE aj zmiešaného a virtuálnych športov. Telefón nedoložený.",
    "cashout": "Voliteľný „predaj“ až keď storno nie je možné; nie refund.",
    "sources": [
      "https://hp.etipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026v2.pdf",
      "https://hp.etipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026_dodatok01.pdf",
      "https://moj.etipos.sk/dokumenty/vseobecne-podmienky"
    ],
    "rank": 3
  },
  "TipsportSK": {
    "online": "verified",
    "minutes": null,
    "conditions": "Pri aktivácii najmenej 30 s od prijatia, bez LIVE a zneužitia. Pred štartom overiť na tikete; koniec príjmu nie je výslovný deadline storna. Telefón len podpora.",
    "cashout": "Dohoda, vylúčená pri dostupnom storne.",
    "sources": [
      "https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf",
      "https://minshara.tipsport.org/datafiles/vseobecne-podmienky-hazardnych-hier-tssk-od-682025-sk-1754460819.pdf"
    ],
    "rank": 4
  },
  "MonacoBetSK": {
    "online": "verified",
    "minutes": null,
    "conditions": "Ak aktivované, najmenej 30 s od prijatia, aj kratšie pri konci príjmu či rozohraní. Bez nároku, bez LIVE aj kombinácií s LIVE. Telefonické storno nedoložené.",
    "cashout": "Len ak ponúknuté, nie pri možnosti storna, prehratej alebo neponúkanej príležitosti.",
    "sources": [
      "https://info.monacobet.sk/wp-content/uploads/2026/05/PERIX_Herny-plan_kurzove-stavky_URHH2026_23022026_cista-verzia.pdf",
      "https://info.monacobet.sk/wp-content/uploads/2026/11/PERIX_Dodatok-c.2_Kurzove-stavky_30102026-doplnene.pdf",
      "https://info.monacobet.sk/herny-plan/",
      "https://info.monacobet.sk/wp-content/uploads/2026/06/Dodatok-c.-1-k-hernemu-planu.pdf"
    ],
    "rank": 4
  },
  "Synottip": {
    "online": "unavailable",
    "minutes": null,
    "conditions": "Len telefonická žiadosť na zákaznícku linku, najmenej 10 min od prijatia, ak do štartu zostáva aspoň 10 min. Nie LIVE, zákaz zneužitia.",
    "cashout": "Internetová dohoda, nie počas dostupného storna.",
    "sources": [
      "https://www.synottip.sk/herny-plan",
      "https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP",
      "https://www.synottip.sk/ContentManagementData/VOP.pdf",
      "https://www.synottip.sk/kontakty"
    ],
    "rank": 5
  },
  "Stake": {
    "online": "unavailable",
    "minutes": null,
    "conditions": "Hráč prijatú stávku nezruší ani pred štartom, ani telefonicky. Edit Bet nie je storno. Slovensko je medzi zakázanými jurisdikciami.",
    "cashout": "Len vybrané Singles/Multi, nie Same Game Multi; oneskorenie, nedostupné pri suspendovaní.",
    "sources": [
      "https://stake.com/policies/terms",
      "https://stake.com/policies/sportsbook"
    ],
    "rank": 6
  }
};
  function ordered(legs) {
    return legs.map((l,i) => ({...l, index:i, rule:rules[l.bookmaker]}))
      .sort((a,b) => (a.rule?.rank ?? 99) - (b.rule?.rank ?? 99) || String(a.bookmaker ?? '').localeCompare(String(b.bookmaker ?? '')))
      .map((l,i) => ({...l, order:i+1, storno:l.rule?.conditions ?? 'Neoverené',
        instruction:l.bookmaker === 'Stake' ? 'Nepodávať zo SR · bez storna' :
          `${i+1}. ${i ? `až po prijatí ${i}. nohy` : 'najprv'} — ${l.rule?.online === 'verified' ? 'podmienené online storno' : l.bookmaker === 'Synottip' ? 'iba telefonická žiadosť' : 'storno neoverené'}`}));
  }
  const clock = new Intl.DateTimeFormat('sk-SK', {timeZone:'Europe/Bratislava',hourCycle:'h23',hour:'2-digit',minute:'2-digit'});
  function hours(p, epoch) {
    if (!p) return false;
    const hm = clock.format(epoch*1000).padStart(5,'0');
    return p.start < p.end ? hm >= p.start && hm < p.end : hm >= p.start || hm < p.end;
  }
  globalThis.Assisted = {ordered, hours};
})();
