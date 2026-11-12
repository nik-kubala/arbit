"""Porovnanie dvoch výstupov bt.py: ktoré skupiny spárovaných zápasov a ktoré surebety sa líšia."""
import json
import sys

a = json.load(open(sys.argv[1], encoding="utf-8"))
b = json.load(open(sys.argv[2], encoding="utf-8"))
print("snímok:", len(a["snaps"]), "| spárovaných skupín (rôznych za celý záznam): starý", len(a["groups"]), "nový", len(b["groups"]))
print("zápasov po spojení v poslednej snímke: starý", a["snaps"][-1]["events"], "nový", b["snaps"][-1]["events"])
ga, gb = set(a["groups"]), set(b["groups"])
only_new, only_old = sorted(gb - ga), sorted(ga - gb)
print(f"\nSkupiny len v NOVOM kóde: {len(only_new)}")
for g in only_new:
    print("  +", g, f"[{b['groups'][g]} snímok]")
print(f"\nSkupiny len v STAROM kóde: {len(only_old)}")
for g in only_old:
    print("  -", g, f"[{a['groups'][g]} snímok]")
sa, sb = set(a["surebets"]), set(b["surebets"])
print(f"\nSurebety: starý {len(sa)}, nový {len(sb)}; len v starom {len(sa - sb)}, len v novom {len(sb - sa)}")
for k in sorted(sa - sb):
    print("  - (zmizol)", k, a["surebets"][k])
for k in sorted(sb - sa):
    print("  + (pribudol)", k, b["surebets"][k])
for k in sorted(sa & sb):
    print("  = ", k, a["surebets"][k]["max"], "%")
