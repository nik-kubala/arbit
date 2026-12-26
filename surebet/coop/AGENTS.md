# Kooperatívny PREMATCH (`surebet.coop`)

Pre operátorov a agentov. Platí [koreňový návod](../../AGENTS.md) aj [pravidlá zberu](../bookmakers/AGENTS.md).
Pred zmenou prečítaj [protokol a návrat](../../docs/COOPERATIVE_PREMATCH.md) a [lokálny kontrakt](../../docs/SHARED_CONTRACTS.md).

- Predvolene vypnuté. Jediná autorita na proxmox2; Mac má prednosť. Všetky kontrolované štarty vrátane overenia
  prechádzajú lokálnym plánovačom, AdaptiveRate a spoločným rozpočtom. Pri výpadku autority nepovoľuj nové štarty.
- Zachovaj guard, miestne zákazy oboch uzlov a trvalý STOP. Žiadne automatické obnovovanie, zásahy do účtov ani exekúcie.
- `schema.py` a `protocol.py` kontrolujú oba smery. Iba verejné ceny, odtlačky, časy, stav a rozdelenie práce.
  Žiadny voľný text, interné ID kandidátov, `extra`, adresy ani tajomstvá. Význam a pravidlá trhu vždy pochádzajú
  z lokálneho `Catalogue`. `Mirror` nemá právomoc prideliť prenájom ani povoliť požiadavku.
- Z dočasného adresára s `PYTHONPATH` na checkout spusti `python -m unittest surebet.coop.tests surebet.coop.tests_pair`,
  `python -m surebet.ingestion.tests` a `node --test <repo>/tools/bet365-cdp/test-coop-permit.mjs`.
  Pri zmene protokolu over aj studený štart, odovzdanie prenájmu, oba lokálne Scannery a presné potvrdenia.
