// Jediné miesto s adresami. Testovací mock (python -m surebet.tipsport_feed.e2e) si robí kópiu
// rozšírenia s inými hodnotami; produkčné rozšírenie sleduje len www.tipsport.sk.
export const CONFIG = {
  origin: "https://www.tipsport.sk",
  wsPrefix: "wss://www.tipsport.sk/socket.io/",
  receiverUrl: "http://127.0.0.1:8765",
  autoResyncDefault: false,
  measureDefault: false,      // merací režim kapacity je vždy predvolene vypnutý
  resyncAfterMs: 20000,       // stav musí byť bez snapshotu aspoň 20 s
  resyncMinGapMs: 90000,      // medzi obnoveniami karty aspoň 90 s
  autoMeasureDurationMs: 900000,    // 15 minút od fyzického zatvorenia úvodného detailu
  autoMeasureSetupTimeoutMs: 60000, // príprava aj kontrolný detail: bez opakovaných pokusov
};
