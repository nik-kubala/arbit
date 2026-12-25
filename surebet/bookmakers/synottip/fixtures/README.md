Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti
`python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie
obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.

Súbory vznikli 17. 11. 2026 (~20:58 UTC) odčítaním z `~/bookmaker-captures/synottip/sport.synottip.sk.har`
(HAR z prehliadača, bežné prezeranie ponuky bez prihlásenia do stávkového konta). Z každého záznamu sú
odstránené všetky `Token` polia (request aj odpoveď), SignalR connection token a query parametre; ostali
len telá odpovedí. Kontrola `capture_summary.py --strict`: čisto.

- `prematch_ext_3925289.json.gz` – POST `GetWebStandardEventExt` (EventID 3925289, Bodo Glimt - LASK Linz,
  futbal / Liga majstrov UEFA). Binárny `ReturnValue` (protobuf) s celou ponukou zápasu: 194 detailov,
  754 kurzov; `DetailCount=194` = kompletný (complete=True).
- `live_detail_3891476.json.gz` – SignalR `livehub.subscribeToEventDetail` (Poľsko - Švédsko, futbal /
  Liga národov UEFA, LIVE 2. polčas). Odpoveď `R` s 5 skupinami trhov: 128 detailov, 537 kurzov
  (`DetailsCount=128` = kompletný). State=2/3 s Rate 0 pre pozastavené výsledky.

Súbory vznikli 29. 11. 2026 produkčnou sondou probe1 (offline odčítanie zoznamov a detailov zápasov,
bez prihlásenia; len telá odpovedí v tvare `{"t", "path", "body", "response"}`, binárny `ReturnValue`
protobuf base64). Kontrola `capture_summary.py --strict`: čisto. Dokazujú typy trhov cez viacero športov
(hokej / 1. liga futbal / basketbal / tenis) a viacero zoznamov naraz; nie sú dôkazom vyhodnotenia
(hráčské pravidlá herného plánu sa z nich vyvodiť nedajú).

- `probe_ext_3906268.json.gz` – detail hokejového zápasu (Toronto Marlies - Rochester Americans, AHL),
  74 trhov / 74 detailov.
- `probe_ext_3966550.json.gz` – detail futbalového zápasu (Deportes Concepcion - Universidad de Chile,
  Copa Chile), 72 trhov / 72 detailov.
- `probe_ext_3990278.json.gz` – detail basketbalového zápasu (SL Benfica B - SC Lusitania, Liga Portuguesa),
  65 trhov / 65 detailov.
- `probe_ext_3993929.json.gz` – detail tenisového zápasu (Bataljin, Lawrence - Becerra Otarola,
  Ignacio Antonio, ITF M15), 12 trhov / 12 detailov.
- `live_index_210808.json.gz`, `live_index_210810.json.gz` – POST `GetLiveEventsWL` (celý LIVE index,
  127 udalostí / 14 športov, ~2.1 s od seba). Dvojica snímok zachytáva zmenu kurzu TipID 1053651604
  7.52 -> 7.51 (Handicap -1.5) a TipID 1053651796 3.96 -> 3.97 (Pod 2.5) na zápase 3891476, ktorý je
  rozbalený v `live_detail_3891476.json.gz`.

**SYNTETICKÉ (nie záznam):** stránkovaný zoznam `GetWebStandardEvents` v záznamoch nie je – testy
`tests.list_page`/`tests._event` skladajú stránky samy (obal šport/krajina/súťaž a počty sú vymyslené,
telo zápasu sa preberá bajt po baji z `prematch_ext_3925289.json.gz`). Takéto stránky nie sú dôkazom
o reálnej veľkosti stránky ani o počte zápasov športu; to treba zmerať naživo (COVERAGE.md).
