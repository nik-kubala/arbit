// Jediné miesto s adresami. Testovací mock (python -m surebet.tipsport_feed.e2e) si robí kópiu
// rozšírenia s inými hodnotami; produkčné rozšírenie sleduje len www.tipsport.sk.
export const CONFIG = {
  origin: "https://www.tipsport.sk",
  wsPrefix: "wss://www.tipsport.sk/socket.io/",
  receiverUrl: "http://127.0.0.1:8765",
  autoResyncDefault: false,
  resyncAfterMs: 20000,       // stav musí byť bez snapshotu aspoň 20 s
  resyncMinGapMs: 90000,      // medzi obnoveniami karty aspoň 90 s
};
