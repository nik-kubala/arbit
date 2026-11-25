# Verejné záznamy DOXXbet

Záznamy pochádzajú z výslovne povoleného merania verejnej ponuky 17.–18. 11. 2026. Sú to gzip JSON súbory, nie surové HAR. HTTP snímka má tvar `[{"at": čas_prijatia, "data": verejné_telo}]`; stream má tvar `[{"at": čas_prijatia, "message": správa_hubu}]`. Gzip má deterministické `mtime=0`.

| Súbor | Pôvod a rozsah | Zachované dáta |
|---|---|---|
| `menu-prematch.json.gz` | `GetWholeMenu`, obyčajný katalóg, 17. 11. | Natívne SP/RE/LC uzly a deklarované počty; názov súboru je historický, nejde o čisto PREMATCH menu. |
| `offers-prematch.json.gz` | Globálny `GetOfferList`, `live=-1`, `top=-1`, 17. 11. | 1 346 udalostí: 1 212 s `LiveBetting=N`, 134 s `Y`; 5 797 výberov. Vrátane 92 riadkov bez hlavného trhu a dlhodobých príležitostí bez dvojice tímov. |
| `menu-live.json.gz` | LIVE `GetWholeMenu`, 17. 11. | Natívny LIVE strom a počty z kontrolného ohraničenia. |
| `offers-live.json.gz` | Globálny `GetOfferList`, `live=1`, `top=-1`, 17. 11. | 134 udalostí, 537 výberov; dve udalosti bez hlavného trhu. |
| `menu-probe.json.gz` | Natívny Python klient, 18. 11. | Verejné LIVE menu. Nesúbežné menu/list počty nie sú dôkazom úplného aktuálneho pokrytia. |
| `offers-probe.json.gz` | Natívny Python klient, 18. 11. | 113 udalostí, 385 výberov hlavnej ponuky. |
| `detail-hockey.json.gz` | Natívny `GetOfferEventDetail(81928132)`, 18. 11. | 99 trhov a 296 výberov; metadáta, nezávislé stavy, tooltipy a natívne identifikátory. |
| `detail-hockey-before.json.gz` | Kontrolný detail pred E-only fázou, 18. 11. | 94 trhov a 281 výberov. Je neskorší než `detail-hockey.json.gz`; „before“ znamená pred E-only fázou, nie pred prvou snímkou. |
| `hub-frames.json.gz` | Jedno natívne SignalR spojenie, 18. 11. | 524 správ: 402 `OddsChanged`, 115 `EventChanceTypeChanged`, po jednej `EventChanged` a `EventChangedJson`, dva ACK a tri pingy. Ostatné pingy vynechané; nepoužívať na výpočet celkového prenosu ani garantovanej kadencie. |

Externý pôvod je uložený mimo Git v `DOXXbet_research_2026-11-17.public.json` a `DOXXbet_native_probe_2026-11-18.public.json`. Pôvodné HAR ostávajú mimo repozitára. Sem sa nekopírujú hlavičky, cookies, prihlasovacie údaje, negotiate lease, connection token, súkromná WS URL ani používateľské relácie. Natívne `EventID`, `EventChanceTypeID`, `OddsID`, `TipID` a identifikátory katalógu sú verejné identifikátory ponuky.

Príkaz `capture_summary.py fixtures/*.json.gz --strict` nad všetkými deviatimi súbormi nenašiel credential-like názvy/hodnoty. Heuristická kontrola nenahrádza kontrolu pôvodu dát. Snímky dokazujú mapovanie a zaznamenané zmeny, nie kapacitu multiplexingu, bezstratovosť aktuálneho zdroja ani garantovanú produkčnú frekvenciu.
