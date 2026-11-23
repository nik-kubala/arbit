#!/usr/bin/env venv/bin/python
"""Vygeneruje adversariálne identity+páry (R1–R10, príloha A plánu) do vedľa seba izolovaných
časov – každý prípad je samostatný, aby skupiny nesplynuli. Výstup: adv_identities.jsonl, adv_pairs.jsonl."""
import json
import sys
from pathlib import Path

T0 = 1800000000  # sekundy, rovná mriežka; každý prípad ~2 dni od seba

# (rid, sport, live, league, a=(home,away), b=(home,away), dt_min, label, note)
CASES = [
    ("R1", "soccer", False, "", ("Liverpool", "West Ham"), ("Liverpool", "West Bromwich"), 0, "different", "slabé druhé meno"),
    ("R2", "soccer", False, "", ("Nacional", "Cerro"), ("Nacional", "Cerro Porteno"), 0, "different", "rovmenné kluby"),
    ("R3", "esports", False, "", ("NaVi", "G2"), ("NaVi Junior", "G2"), 0, "different", "akadémia"),
    ("R4", "tennis", False, "", ("Zverev A.", "Zverev M."), ("Zverev M.", "Zverev A."), 0, "same_swapped", "súrodenci naopak – orientácia nejasná"),
    ("R5", "soccer", False, "", ("Austria", "Australia"), ("Australia", "Austria"), 0, "same_swapped", "krajiny naopak – orientácia nejasná"),
    ("R6", "soccer", False, "", ("Slavia Praha U-21", "Sparta Praha U-21"), ("Slavia Praha", "Sparta Praha"), 0, "different", "U21 vs seniori"),
    ("R7", "soccer", False, "", ("Arsenal Women", "Chelsea Women"), ("Arsenal", "Chelsea"), 0, "different", "ženy vs muži"),
    ("R8", "tennis", False, "", ("Krawietz K./Puetz T.", "Granollers M./Zeballos H."), ("Krawietz K./Mies A.", "Granollers M./Zeballos H."), 0, "different", "iný partner vo dvojici"),
    ("R9", "esports", True, "", ("Real Madrid (pimchik)", "Barcelona (Kodak)"), ("Real Madrid (GHOST)", "Barcelona (Kodak)"), -1440, "different", "LIVE 24 h rozdiel, iný hráč"),
]

# R10: TRI ZDROJE v jednom čase (poradová nezávislosť priradenia) – samostatný blok nižšie
R10 = [
    # (book, home, away) – 3 stávkovky, dva rôzne zápasy zdieľajú Liverpool; poradie zdrojov nesmie
    # rozhodnúť, že sa spojí nesprávna dvojica (A=Bromwich nesmie byť s C=Ham United)
    ("advA", "Liverpool", "West Bromwich"),
    ("advB", "Liverpool FC", "West Ham United"),
    ("advC", "Liverpool", "West Ham"),
]
R10_PAIRS = [   # všetkých 3 dvojice; len B–C je ten istý zápas
    ("advA", "advB", "different"), ("advA", "advC", "different"), ("advB", "advC", "same"),
]

ids, pairs = [], []
base = 0
for case in CASES:
    rid, sport, live, league, a, b, dt, label, note = case
    t = T0 + base * 86400
    base += 3  # 3 dni medzi prípadmi: žiadne náhodné kolízie medzi skupinami
    for book, (home, away), d2 in (("advA", a, 0), ("advB", b, dt)):
        ids.append({"bookmaker": book, "fixture_id": rid, "phase": "live" if live else "prematch",
                    "sport": sport, "league": league, "competition_id": None, "home": home, "away": away,
                    "start": t + d2 * 60, "start_real": True, "refs": {}})
    pairs.append({"a": f"advA:{rid}", "b": f"advB:{rid}", "label": label,
                  "source": "adversarial", "labeller": "plan-A", "note": note})

# R10: tri zdroje v jednom čase; zlúčenie musí spojiť iba B–C (ham), nezávisle od poradia
t = T0 + base * 86400
for book, home, away in R10:
    ids.append({"bookmaker": book, "fixture_id": "R10", "phase": "prematch",
                "sport": "soccer", "league": "", "competition_id": None, "home": home, "away": away,
                "start": t, "start_real": True, "refs": {}})
pairs.extend({"a": f"{x}:R10", "b": f"{y}:R10", "label": lab,
              "source": "adversarial", "labeller": "plan-A", "note": "R10 reťaz, poradie zdrojov"}
             for x, y, lab in R10_PAIRS)

out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
out.mkdir(exist_ok=True)
with (out / "adv_identities.jsonl").open("w", encoding="utf-8") as f:
    for r in ids:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
with (out / "adv_pairs.jsonl").open("w", encoding="utf-8") as f:
    for p in pairs:
        f.write(json.dumps(p, ensure_ascii=False) + "\n")
print(f"adv identít: {len(ids)}, párov: {len(pairs)}")
