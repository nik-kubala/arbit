# TIPOS – integrácia

[Balík `tipos`](../../../surebet/bookmakers/tipos/) · `INFO.bookmaker=Tipos` · rodina `Tipos` · [web](https://tipkurz.etipos.sk)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

`TiposAdapter` zbiera PREMATCH cez katalóg a stránkované zoznamy s kurzami. Voliteľný in-play zdroj používa
zoznam hlavných trhov a podľa dostupnosti aj detail cez SignalR.

## Objavovanie zápasov a trhov

`api.py`: `GetWebStandardCategories` dodá športy, `GetWebStandardEvents` vráti strom udalostí podľa `GameIds`,
`Top` a `Skip`. Pri nových typoch sa filter rozšíri. Na cielenú obnovu slúži `GetWebStandardEventExt`.

## Transport a protokoly

Natívny HTTP klient dekóduje údaje PREMATCH vo formáte protobuf. Pre in-play číta JSON z `GetLiveEventsWL`.
Voliteľný `livehub` posiela cez WebSocket snímku zápasu pri začatí odberu aj pri každej zmene.

## Úvodný stav a priebežné aktualizácie

Stránka potvrdzuje prítomné trhy. Až dokončený prechod športom so stabilným počtom umožní odstránenie
chýbajúcich udalostí. `ready()` sleduje prvý dokončený prechod PREMATCH, `ready(live=True)` prvú odpoveď
in-play zoznamu. Použiteľnosť každého prúdu určuje `Health`. Zastavený alebo zablokovaný zber je nepoužiteľný.

## Prečo táto stratégia

Zoznam s viacerými typmi trhov znižuje potrebu individuálnych detailov. Rýchle čiastkové obnovenie uchová
pôvodný čas ostatných trhov. Natívny adaptér nepotrebuje Chrome.

## Znovupoužité spoločné komponenty

`BaseHttpAdapter` vytvára samostatný `BatchBuilder` pre `prematch` a pri `TIPOS_LIVE_SEC > 0` aj pre `live`.
Podľa efektívneho `adapter.info` si Runner vyžiada zámky producenta iba pre tieto prúdy. Vnútri Tiposu
chráni spoločný zámok skladanie dávok aj `resync(source)`. Ďalšiu snímku odošle iba vyžiadaný prúd;
neznámy alebo vypnutý prúd ostatné dávky neovplyvní.

`PoliteHTTP` a `PacedWorkerPool` riadia tempo a súbeh. Dekódovanie ponuky zostáva v `api.py`, SignalR v `signalr.py`.

## Mapovanie na kontrakt

`mapping.py` zachováva v PREMATCH `Id` zápasu, `Detail.ID` trhu a `TipID` výberu. Z `Game.ID` odvodzuje typ.
Jednotlivé čiary rovnakého typu tvoria samostatné trhy.

## Konfigurácia, spustenie, testy

Pre už povolený lokálny zdroj bez vzdialeného presmerovania:
`BOOKMAKERS=tipos TIPOS_LIVE_SEC=0 python -m surebet.ingestion serve`. Inspector číta export `/odds/v1`.
Offline test z dočasného adresára s `PYTHONPATH` nastaveným na koreň repozitára:
`python -m surebet.bookmakers.tipos.tests`.

## Ladenie

V `python -m surebet.ingestion status` sleduj čakajúce športy, zápasy a trhy. `syncing` pred prvým prechodom
odlíš od `stale` po zlyhaní obnovy. Pri chýbajúcich detailoch skontroluj `DetailCount`.

## Známe obmedzenia

Predvolená konfigurácia adaptéra filtruje rozpoznané simulácie SRL. Bez použiteľného odberu detailov má
in-play len hlavné trhy zo zoznamu. Dostupnosť tohto odberu závisí od konfigurácie transportu.
