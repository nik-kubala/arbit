# Kooperatívny PREMATCH (`surebet.coop`)

Pre operátorov a agentov. Platí [koreňový návod](../../AGENTS.md) aj [pravidlá zberu](../bookmakers/AGENTS.md).
Pred zmenou prečítaj [protokol a návrat](../../docs/COOPERATIVE_PREMATCH.md) a [lokálny kontrakt](../../docs/SHARED_CONTRACTS.md).

- Predvolene vypnuté. Oba režimy vyžadujú `coop/3`. Základný režim vyžaduje autoritu na proxmox2. Voliteľné prevzatie:
  po spárovaní rozhoduje pri výpadku miestna autorita iba v medziach svojho podielu. Časový limit nikdy
  neuvoľní celý rozpočet. Každý štart vrátane overenia vyžaduje plánovač, AdaptiveRate a platené povolenie.
- Natívny zber ostáva zavretý. Chýbajúci doklad alebo nedostupné `coop/info` nikdy nenahrádzaj rozhraním CDP.
- Zachovaj guard, miestne zákazy oboch uzlov a trvalý STOP. Pri voliteľnom prevzatí chýbajúce miestne schválenie
  alebo preukázaná séria miestnych chýb spojenia vylúči daný uzol. Neistý vstup, spoločná pauza
  a zákaz blokujú oba uzly. Neurčitú pauzu nikdy neuvoľní časovač ani samotné `stale`
  (iba výslovný dôkaz `clear` po skončení pauzy Fortuny pri studenom štarte). Dôkaz musí niesť identitu
  uloženej pauzy alebo jej neskoršieho predĺženia; čas hlásenia nestačí. Pri Fortune over aj prvú
  pauzu medzi `rate.observe()` a `_sync_rate()`: vyžaduje spoločný `hold` s identitou, zákaz má prednosť.
  Opakované čítanie nesmie posunúť čas hlásenia. Žiadne automatické schvaľovanie, zásahy do účtov ani exekúcie.
- `pause.py`: pri chybe zápisu časovača odvolaj prenájom a hlás `hold` do obnovy zápisu. Chyba disku
  nesmie vytvoriť STOP. Over oba uzly, reštart s dlhším `.pending` než `.pause` a izoláciu poškodenej
  stávkovky. Neznámy záznam nesmie prepísať nová pauza ani uvoľniť `ready`.
- `hold.py`, `stop.py`: pred zápisom odvolaj prenájom. ENOSPC na `.hold` jednej stávkovky nesmie
  prerušiť `hello` ani prenos STOP inej cez `lease` či `hello`. Zachovaj `.hold` aj `.hold.pending`
  (prázdny znamená `hold`), `.stop` aj `.stop.pending`. Cez `surebet.coop.tests_failover.TerminalStop`
  over oba smery aj poradia, platené povolenia a reštart bez spojenia.
- `schema.py` a `protocol.py` kontrolujú oba smery. Iba verejné ceny, odtlačky, časy, stav a rozdelenie práce.
  Žiadny voľný text, interné ID kandidátov, `extra`, adresy ani tajomstvá. Význam a pravidlá trhu vždy pochádzajú
  z lokálneho `Catalogue`. `Mirror` nemá právomoc prideliť prenájom ani povoliť požiadavku.
- Z dočasného adresára s `PYTHONPATH` na checkout spusti
  `python -m unittest surebet.coop.tests surebet.coop.tests_pair surebet.coop.tests_remediation surebet.coop.tests_failover`,
  `python -m surebet.coop.simulation`,
  `python -m surebet.ingestion.tests` a `node --test <repo>/tools/bet365-cdp/test-coop-permit.mjs`.
  Pri zmene protokolu over aj studený štart, odovzdanie prenájmu, oba lokálne Scannery a presné potvrdenia.
