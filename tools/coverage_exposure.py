"""Expozícia krížového pokrytia voči jednotlivým rodinám stávkoviek – offline, stdlib, bez siete.

Vstup: JEDEN anonymizovaný JSON export z `tools/market_coverage.py --json`
(tvar {"books": {...}, "groups": [...]}; skupiny = výstup cross_groups: (šport, kľúč bez čiary)
emitovaný aspoň dvoma rodinami). Dnešné súčty v markdown výstupe skryjú závislosť od jednej
rodiny; tento nástroj ju meria kontrafaktuálne: pre každú odlišnú rodinu ju zo všetkých skupín
odstráni a spočíta, koľko distinct (šport, kľúč) skupín klesne pod 2 zostávajúce nezávislé
rodiny, koľko sa stane krehkými (3→2) a koľko zostane celkovo. Rodiny zoradí podľa straty
a vypíše globálne počty robustných (≥ 3 rodiny) a krehkých (práve 2) skupín.

Použitie:
    python3 tools/coverage_exposure.py export.json [--markdown] [--max-evidence N]

Výstup (predvolene JSON na stdout; publikum Agent/AI telemetria, analytik sanitizovaných dát):
  - odkazy na skupiny sú 1-based indexy (#1..#N) v poli "groups" vstupu – konkrétny,
    akcieschopný dôkaz pre analytika priamo voči originálnemu exportu;
  - rodiny sa označujú LEN deterministickými poradovými odkazmi F1..Fn (názvy rodín vo vstupe
    zoradené vzostupne); surové názvy rodín, športov a kľúčov sa NIKDY nevypisujú;
  - dôkazné zoznamy indexov sú obmedzené na --max-evidence položiek (predvolene 50)
    plus príznak "truncated"; skutočné počty sú vždy úplné.

Validácia (fail closed): tvar exportu, duplicitné rodiny v skupine, duplicitné skupiny
(šport, kľúč), neúplný export (neprázdne books[].errors), prázdne pole "groups", skupina
s menej ako 2 rodinami (kontrakt cross_groups emituje len ≥ 2), rodina zo skupín chýbajúca
v "books". Žiadne hardcoded stávkovky – všetko sa odvodzuje zo vstupu. Chybové hlásenia sú
ohraničené (≤ 200 znakov) a neobsahujú surové hodnoty ani cesty.
Exit kódy: 0 = analýza OK; 1 = chyba čítania súboru / JSON syntaxe; 2 = chyba argumentov;
3 = neplatný obsah exportu (validácia).

Upozornenia (caveats – aj v výstupe):
  - Prítomnosť rodiny v skupine NIE je dôkaz rovnakého reálneho zápasu ani kompatibilných
    pravidiel vyhodnotenia; nástroj nemá žiadnu settlemen logiku a pole "pairs" ignoruje.
  - Kontrafaktuálne odstránenie je hypotetické; nemeria kurzy, limity, dostupnosť ani
    koreláciu rodín medzi sebou.
  - Rodiny nemusia byť nezávislé (rovnaký vlastník, platforma alebo dátový zdroj);
    počet rodín v skupine nie je počet nezávislých protistrán.
  - Vstup je jediný okamih anonymizovaného exportu; neúplné exporty sa odmietajú
    namiesto tichého dopočítania.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA = "coverage-exposure/1"
DEFAULT_MAX_EVIDENCE = 50
MAX_ERROR_LEN = 200

CAVEATS = (
    "Prítomnosť rodiny v skupine nie je dôkaz rovnakého reálneho zápasu ani kompatibilných "
    "pravidiel vyhodnotenia; nástroj nemá settlemen logiku.",
    "Kontrafaktuálne odstránenie rodiny je hypotetické; nemeria kurzy, limity, dostupnosť "
    "ani koreláciu rodín.",
    "Rodiny nemusia byť nezávislé (rovnaký vlastník, platforma alebo dátový zdroj); počet "
    "rodín nie je počet nezávislých protistrán.",
    "Vstup je jeden anonymizovaný export tools/market_coverage.py --json; neúplné exporty "
    "(books[].errors) sa odmietajú.",
    "Surové názvy rodín, športov a kľúčov sa nevypisujú; odkazy F1..Fn a #i sú deterministické "
    "voči vstupu.",
)


class ExportError(ValueError):
    """Neplatný vstupný export; správa je ohraničená a neobsahuje surové hodnoty ani cesty."""


def _fail(msg: str) -> ExportError:
    return ExportError(msg[:MAX_ERROR_LEN])


def load_export(path: Path):
    """Prečíta a parsuje JSON export; OSError/UnicodeDecodeError/JSONDecodeError necháva na volajúceho."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def validate(data):
    """Overí tvar exportu (fail closed).

    Vráti (skupiny v poradí vstupu, vzostupne zoradené rodiny vyskytujúce sa v skupinách,
    množina rodín z 'books', počet záznamov v 'books'). Vyvolá ExportError pri akomkoľvek
    porušení kontraktu; hlásenia odkazujú len na pozície (#i), nie na hodnoty.
    """
    if not isinstance(data, dict):
        raise _fail("vstup nie je JSON objekt")
    books = data.get("books")
    groups_raw = data.get("groups")
    if not isinstance(books, dict):
        raise _fail("chýba alebo je neplatný objekt 'books'")
    if not isinstance(groups_raw, list):
        raise _fail("chýba alebo je neplatné pole 'groups'")
    book_families = set()
    incomplete = 0
    for _key, entry in books.items():
        if not isinstance(entry, dict):
            raise _fail("neplatný záznam v 'books' (očakáva sa objekt)")
        fam = entry.get("family")
        errs = entry.get("errors")
        if not isinstance(fam, str) or not fam:
            raise _fail("záznam v 'books' bez neprázdneho reťazca 'family'")
        if not isinstance(errs, list):
            raise _fail("záznam v 'books' bez poľa 'errors'")
        if errs:
            incomplete += 1
        book_families.add(fam)
    if incomplete:
        raise _fail(f"neúplný export: {incomplete} záznamov v 'books' má neprázdne 'errors'")
    if not groups_raw:
        raise _fail("pole 'groups' je prázdne")
    groups = []
    seen = {}
    for i, g in enumerate(groups_raw, 1):
        if not isinstance(g, dict):
            raise _fail(f"skupina #{i} nie je objekt")
        sport, key, fams = g.get("sport"), g.get("key"), g.get("families")
        if not isinstance(sport, str) or not sport:
            raise _fail(f"skupina #{i}: 'sport' musí byť neprázdny reťazec")
        if not isinstance(key, str) or not key:
            raise _fail(f"skupina #{i}: 'key' musí byť neprázdny reťazec")
        if not isinstance(fams, list):
            raise _fail(f"skupina #{i}: 'families' musí byť pole")
        if not fams:
            raise _fail(f"skupina #{i}: prázdne 'families'")
        if any(not isinstance(f, str) or not f for f in fams):
            raise _fail(f"skupina #{i}: neplatný záznam rodiny v 'families'")
        if len(fams) < 2:
            raise _fail(f"skupina #{i}: menej ako 2 rodiny (kontrakt cross_groups emituje >= 2)")
        if len(set(fams)) != len(fams):
            raise _fail(f"skupina #{i}: duplicitná rodina v 'families'")
        ident = (sport, key)
        if ident in seen:
            raise _fail(f"duplicitná skupina (sport, key) na pozíciách #{seen[ident]} a #{i}")
        seen[ident] = i
        groups.append({"sport": sport, "key": key, "families": list(fams)})
    unknown = {f for g in groups for f in g["families"]} - book_families
    if unknown:
        raise _fail(f"skupiny odkazujú na {len(unknown)} rodín, ktoré nie sú v 'books'")
    families = sorted({f for g in groups for f in g["families"]})
    return groups, families, book_families, len(books)


def _evidence(indexes: list[int], cap: int) -> dict:
    return {"count": len(indexes), "groups": indexes[:cap], "truncated": len(indexes) > cap}


def analyze(groups, families, book_families, books_total,
            max_evidence: int = DEFAULT_MAX_EVIDENCE) -> dict:
    """Kontrafaktuálna analýza odstránenia každej rodiny; vráti report so schémou SCHEMA.

    Pre rodinu F a skupinu s n rodinami obsahujúcu F: n=2 → po odstránení 1 (pod 2),
    n=3 → 2 (krehká 3→2), n≥4 → zostáva robustná. Skupiny bez F sa nemenia.
    """
    total = len(groups)
    sizes = [len(g["families"]) for g in groups]
    robust = sum(1 for n in sizes if n >= 3)
    fragile = sum(1 for n in sizes if n == 2)
    by_count = {}
    for n in sizes:
        by_count[str(n)] = by_count.get(str(n), 0) + 1
    entries = []
    for j, label in enumerate(families):
        containing = [i for i, g in enumerate(groups, 1) if label in g["families"]]
        drop = [i for i in containing if len(groups[i - 1]["families"]) == 2]
        frag = [i for i in containing if len(groups[i - 1]["families"]) == 3]
        entries.append({
            "ref": f"F{j + 1}",
            "groups_containing": len(containing),
            "drop_below_2": _evidence(drop, max_evidence),
            "become_fragile_3to2": _evidence(frag, max_evidence),
            "remain_at_least_2": total - len(drop),
            "remain_robust_3plus": robust - len(frag),
        })
    order = sorted(range(len(entries)),
                   key=lambda j: (-entries[j]["drop_below_2"]["count"],
                                  -entries[j]["become_fragile_3to2"]["count"], j))
    return {
        "schema": SCHEMA,
        "tool": "tools/coverage_exposure.py",
        "input": {
            "groups_total": total,
            "families_in_groups": len(families),
            "books_total": books_total,
            "families_in_books_not_in_groups": len(book_families - set(families)),
        },
        "refs": {
            "groups": "1-based index (#1..#N) v poli 'groups' vstupného exportu",
            "families": "F1..Fn = vzostupne zoradené názvy rodín vo vstupe; surové názvy sa nevypisujú",
        },
        "global": {
            "groups_total": total,
            "robust_3plus": robust,
            "fragile_exactly_2": fragile,
            "by_family_count": dict(sorted(by_count.items(), key=lambda kv: int(kv[0]))),
        },
        "families": entries,
        "ranking": {
            "rule": "zostupne podľa (drop_below_2.count, become_fragile_3to2.count); "
                    "zhody podľa poradového odkazu vzostupne",
            "order": [entries[j]["ref"] for j in order],
        },
        "caveats": list(CAVEATS),
    }


def markdown(report: dict) -> str:
    """Slovenský markdown súhrn (rovnaké dáta ako JSON, len čitateľná forma)."""
    g = report["global"]
    lines = [
        "# Expozícia krížového pokrytia voči rodinám stávkoviek",
        "",
        f"Skupín spolu: {g['groups_total']} · robustné (≥ 3 rodiny): {g['robust_3plus']} · "
        f"krehké (práve 2): {g['fragile_exactly_2']} · "
        f"rodiny v skupinách: {report['input']['families_in_groups']}",
        "",
        "Kontrafaktuálne odstránenie rodiny (zoradené podľa straty):",
        "",
        "| # | Rodina | Skupiny s ňou | Klesne pod 2 | Krehké 3→2 | Zostane ≥ 2 | Zostane robustných |",
        "|---|---|---|---|---|---|---|",
    ]
    by_ref = {e["ref"]: e for e in report["families"]}
    for rank, ref in enumerate(report["ranking"]["order"], 1):
        e = by_ref[ref]
        lines.append(f"| {rank} | {ref} | {e['groups_containing']} | {e['drop_below_2']['count']} | "
                     f"{e['become_fragile_3to2']['count']} | {e['remain_at_least_2']} | "
                     f"{e['remain_robust_3plus']} |")
    lines += ["", "Dôkaz – 1-based indexy skupín vo vstupe (zoznamy obmedzené na --max-evidence):", ""]
    for e in report["families"]:
        parts = []
        d, f = e["drop_below_2"], e["become_fragile_3to2"]
        if d["count"]:
            parts.append("klesne pod 2: " + ", ".join(f"#{i}" for i in d["groups"])
                         + (" …" if d["truncated"] else ""))
        if f["count"]:
            parts.append("krehké 3→2: " + ", ".join(f"#{i}" for i in f["groups"])
                         + (" …" if f["truncated"] else ""))
        if parts:
            lines.append(f"- {e['ref']}: " + "; ".join(parts))
    lines += ["", "## Upozornenia", ""] + [f"- {c}" for c in report["caveats"]]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Offline expozícia krížového pokrytia voči rodinám stávkoviek "
                    "z jedného exportu tools/market_coverage.py --json.")
    ap.add_argument("export", type=Path,
                    help="jeden anonymizovaný JSON export (výstup --json z market_coverage.py)")
    ap.add_argument("--markdown", action="store_true",
                    help="vypísať slovenský markdown súhrn namiesto JSON")
    ap.add_argument("--max-evidence", type=int, default=DEFAULT_MAX_EVIDENCE,
                    help=f"max. počet indexov skupín v dôkaze na rodinu (predvolene {DEFAULT_MAX_EVIDENCE})")
    a = ap.parse_args(argv)
    if a.max_evidence < 1:
        ap.error("--max-evidence musí byť >= 1")
    try:
        data = load_export(a.export)
    except OSError:
        print("vstupný súbor sa nepodarilo prečítať", file=sys.stderr)
        return 1
    except (json.JSONDecodeError, UnicodeDecodeError):
        print("vstup nie je platný JSON", file=sys.stderr)
        return 1
    try:
        groups, families, book_families, books_total = validate(data)
    except ExportError as e:
        print(str(e), file=sys.stderr)
        return 3
    report = analyze(groups, families, book_families, books_total, max_evidence=a.max_evidence)
    if a.markdown:
        print(markdown(report), end="")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
