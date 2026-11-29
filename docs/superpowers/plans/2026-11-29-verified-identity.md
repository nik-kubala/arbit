# Plán: overená identita a aktuálna autorita

**Cieľ:** zvýšiť doložené pokrytie a znížiť opakovanú prácu bez prenesenia oprávnenia publikovať na matcher. Špecifikácia: zadanie vlastníka, incident a `docs/verified-event-identity.md`. Python 3.11/3.14 + existujúci SQLite register, bez novej závislosti.

1. Základ `2f2015ac`, samostatná vetva. Použiť lokálne nahraté dáta a read-only údaje hosta, nie zber. Zmerať pôvodnú plnú aj teplú cestu a overiť štyri natívne identity, nie zhodu cache.
2. `identity.py`/`matcher.py`: oddeliť kandidatúru, oboch účastníkov, inštanciu a kohortu. Nové prípustné pravidlo musí mať samostatný dôkaz, kontrolu konkurenčných hlavičiek a negatívny prípad. Chýbajúci dôkaz nevyrábať.
3. `match_store.py`/`identity_registry_cli.py`: zachovať scoped záznamy, revokácie a návrhy; zdokumentovať pôvod a nezávislosť každého importu. Importovať len explicitne schválené väzby do pripravenej kópie, hromadný konflikt nesmie nič prepísať.
4. `publication.py`, `ingestion/store.py`, `inspector/hub.py` a používatelia: profil určí podiel opakovaného čítania natívnych hlavičiek. Zrýchliť odvodené hodnoty, nie udeliť trvalé povolenie. Overiť aj cenu, identitu trhu/výberu, prúd, autoritu, triedu, lehotu bez delty, nového konkurenta a revokáciu medzi dvoma pokusmi.
5. `tools/`, testy a doménové správy: rovnaký merací nástroj nad základom a kandidátom, zvlášť pozorované produkčné pokrytie a nezávisle označené náprotivky. Historické legacy rozhodnutia nie sú zdrojom pravdy.
6. Nezávislé review resolvera a publikačnej cesty. Plná offline sada na oboch verziách, izolované demo a scenár Inspector/scanner. Lokálny commit. Bez zmeny zberu, settlementu, vkladov, produkcie alebo zlúčenia.
