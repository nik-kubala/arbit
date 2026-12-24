# Overenie proxy a zoznam SK stávkoviek

Operátor musí vedieť otestovať neuložené údaje bez kontaktovania stávkovky. Inspector má výstupný filter; blokuje aj TCP k uloženým proxy. Test aj obnova dnes bežia v tomto filtri. Chýbajúci PySocks sa týka iba SOCKS. Záznam STOP pre MonacoBetSK má samostatnú príčinu HTTP 403.

## Možnosti

Schválená samostatná služba s Unix socketom overí verejnú proxy voči pevnému neutrálnemu cieľu. Je potrebná ďalšia jednotka, zostáva však izolácia Inspectora. Výnimky vo filtri by vyžadovali zmenu správcom pri každej novej adrese.

## Pravidlá

Test a uloženie zostavia zhodnú trasu. Prázdne údaje sa zachovajú na rovnakej trase. Zmena adresy nesmie preniesť uložené heslo. Žiadny automatický DIRECT. HTTP má upozornenie; HTTPS overuje certifikát. SOCKS5 používa vzdialené DNS. Výsledky a logy neobsahujú adresu ani prístupové údaje.

Obnova potrebuje výslovné potvrdenie povoleného prístupu, aktuálnu revíziu STOP aj úspešný test uloženej proxy. Samotné uloženie STOP nezruší. Chrome zachová šifrovaný prenos a oddelené oprávnenia. Spoločný register dodá všetky SK značky vrátane SYNOTtip a MonacoBetSK do Proxy, Chrome, LIVE a EUR. Nový záznam nedáva oprávnenie na stávky. Bez redizajnu, nasadenia či živého testovania.
