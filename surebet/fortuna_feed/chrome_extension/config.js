// Konfigurácia rozšírenia „Surebet – Fortuna browser zber“.
//
// Navštevuje iba verejné stránky, samo volá iba verejné REST/WS ponuky.
// Testovací E2E override (nemení produkciu): skopíruj priečinok rozšírenia do temp adresára
// a prepíš presne tieto štyri kľúče, alebo nastav chrome.storage.local {testConfig: {...}}
// (popup potom zobrazuje banner, kým je override aktívny):
//   pageOrigins: ["http://127.0.0.1:PORT"]
//   apiOrigins:  ["http://127.0.0.1:PORT"]
//   wsPrefixes:  ["ws://127.0.0.1:PORT/stomp/"]
//   receiverUrl: "http://127.0.0.1:8768"
export const CONFIG = {
  // Presné originy natívnych stránok, ktoré smie rozšírenie vlastniť, navigovať a čítať.
  pageOrigins: ["https://www.ifortuna.sk"],
  // Presné originy verejného REST API ponuky (prvý používa zberová karta).
  apiOrigins: ["https://api.ifortuna.sk", "https://www.ifortuna.sk"],
  // Presné prefixy fyzických SockJS/STOMP WebSocketov (bez session cesty).
  wsPrefixes: ["wss://ws-offer.ifortuna.sk/stomp/"],
  // Loopback receiver; presne ten, ktorý vráti párovanie (predvolene 127.0.0.1:8768).
  receiverUrl: "http://127.0.0.1:8768",
};

// Tvrdé limity: fronta je ohraničená počtom AJ bajtmi, čítanie stránky je ohraničené.
export const LIMITS = {
  maxQueueMessages: 20000,
  maxQueueBytes: 64e6,
  maxBatchMessages: 200,
  maxBatchBytes: 1500000,
  maxLinksPerPass: 200,
  maxLinksPerMessage: 200,
  anchorPassesMs: [0, 1500, 4000],
  pollActiveMs: 2000,
  pollIdleMs: 3000,
  pollBackoffMs: 15000,
  tickMs: 1000,
  statsMs: 5000,
  alarmMinutes: 0.5,
  pauseMaxSec: 300,
  collectorRetrySec: 10,
  collectorRecentSec: 15,
  collectorStepFailures: 5,
  collectorPendingSec: 60,
  collectorQueueMessages: 10000,
  collectorQueueBudgetBytes: 48e6, // 16 MB zostáva pre WS a ostatné správy.
  // Rovnaké ako maxResourceBufferSize v background.js a targets.js; väčšie telo = rest_error body_unavailable.
  detailMaxBytes: 8e6,
  // Adaptívne tempo: +1 karta za každé zdravé 60 s okno s reálnym backlogom,
  // zníženie hneď po 2 timeoutoch alebo 4 chybových navigáciách bez rýchleho dokončenia.
  rampWindowSec: 60,
  reduceTimeouts: 2,
  reduceFaults: 4,
  hardMinTabs: 1,
  hardMaxTabs: 32,
};
