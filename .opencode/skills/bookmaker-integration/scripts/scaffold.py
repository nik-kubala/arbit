#!/usr/bin/env python3
"""Create surebet/bookmakers/<key>/ from the skill templates.

Run from the repository root:
    python .opencode/skills/bookmaker-integration/scripts/scaffold.py nike --bookmaker NikeSK --family Nike \
        --site https://www.nike.sk

Creates __init__.py, mapping.py, adapter.py, tests.py, INTEGRATION.md, COVERAGE.md, VERIFICATION.md and
fixtures/. Never overwrites an existing package. The generated tests fail (NotImplementedError) until the
adapter is implemented; `python -m surebet.tests` runs them automatically, so finish or remove the package
before committing.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TEMPLATES = SKILL / "templates"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("key", help="package name and BOOKMAKERS value: lowercase letters, digits, underscore")
    ap.add_argument("--bookmaker", required=True, help="scanner identity used in Quote.bookmaker, e.g. NikeSK")
    ap.add_argument("--family", required=True, help="same family = same bookmaker company (never arbitraged)")
    ap.add_argument("--site", required=True, help="public website URL")
    ap.add_argument("--mode", choices=("native", "cdp"), default="native")
    ap.add_argument("--root", type=Path, default=Path.cwd(), help="repository root (default: cwd)")
    a = ap.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9_]*", a.key):
        print(f"invalid key {a.key!r}: use lowercase letters, digits, underscore")
        return 2
    bookmakers = a.root / "surebet" / "bookmakers"
    if not (bookmakers / "__init__.py").exists():
        print(f"{bookmakers} not found – run from the repository root or pass --root")
        return 2
    target = bookmakers / a.key
    docs = a.root / "docs" / "bookmakers" / a.key
    if target.exists() or docs.exists():
        print("Package or documentation already exists – not overwriting")
        return 1
    if any(re.search(r'["\\\r\n{}]', field) for field in (a.bookmaker, a.family, a.site)):
        ap.error("invalid metadata")
    values = {"KEY": a.key, "BOOKMAKER_ID": a.bookmaker, "BOOKMAKER": a.bookmaker, "FAMILY": a.family,
              "SITE": a.site, "MODE": a.mode, "CLASS": "".join(p.capitalize() for p in a.key.split("_"))}

    def render(text: str) -> str:
        return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values.get(m.group(1), m.group(0)), text)

    target.mkdir()
    docs.mkdir(parents=True)
    (target / "fixtures").mkdir()
    (target / "fixtures" / "README.md").write_text(
        "Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti\n"
        "`python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie\n"
        "obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.\n",
        encoding="utf-8")
    made = []
    for src in sorted((TEMPLATES / "package").glob("*.tmpl")):
        dst = target / src.name.removesuffix(".tmpl")
        if dst.name == "adapter.py" and a.mode == "cdp":
            src = TEMPLATES / "chrome_adapter.py.tmpl"
        dst.write_text(render(src.read_text(encoding="utf-8")), encoding="utf-8")
        made.append(dst)
    for name in ("INTEGRATION.md", "COVERAGE.md", "VERIFICATION.md"):
        dst = docs / name
        dst.write_text(render((TEMPLATES / name).read_text(encoding="utf-8")), encoding="utf-8")
        made.append(dst)
    for p in made:
        print(f"created {p.relative_to(a.root)}")
    print(f"\nnext: implement tests.py -> mapping.py -> adapter.py; run offline in a temporary directory\n"
          f"  python -m surebet.bookmakers.{a.key}.tests\n"
          f"  python -m surebet.ingestion evidence {a.key}\n"
          f"  python .opencode/skills/bookmaker-integration/scripts/check_inspector.py {a.key} [--inspector <worktree>]\n"
          f"  python .opencode/skills/bookmaker-integration/scripts/check_integration.py {a.key} [--inspector <worktree>]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
