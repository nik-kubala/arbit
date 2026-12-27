"""Offline decompozícia zmeny podielu overenej identity podľa športu.

Použitie:
  python3.13 -B tools/identity_mix.py PRED.json POTOM.json

Vstupom sú dva existujúce sanitizované ``TelemetrySnapshot`` JSON súbory, alebo
analytics bundle s vnoreným kľúčom ``snapshot``. Čítajú sa iba polia
``sport_stats[].group``, ``n_identity_verified`` a ``n_all_2leg``; ostatné polia sa
ignorujú a do výstupu sa nedostanú. Nástroj je stdlib-only, nevolá sieť a nevykonáva
prihlásenia, stávky ani zmeny konfigurácie.

Význam výstupu:
  ``all_group``    surový podiel vo všetkých skupinách pred a po;
  ``common_group`` surový podiel a coverage menovateľov na spoločných skupinách
                   s nenulovým ``n_all_2leg`` v oboch snapshote;
  ``decomposition`` adjusted after počítaný baseline váhami (pred ``n_all_2leg``)
                   na after mierach jednotlivých športov. ``within_sport_pp`` je
                   zmena pri nezmenenom mixe, ``sport_mix_pp`` je zvyšok zmeny
                   surového common-group podielu. Obe zložky sú v percentuálnych
                   bodoch a ich súčet je ``common_change_pp``.

Syntetický príklad: surový podiel 82 % -> 28 %, adjusted after 92 %, within
+10 pp a mix -64 pp. ``sign_reversal`` označuje opačné znamienko common-group
surovej zmeny a within-sport zložky; výpočet používa racionálnu aritmetiku a
malú toleranciu, aby float šum nevytváral falošné otočenie znamienka.

Obmedzenia a caveats: ide o offline deskriptívnu analýzu, nie o overenie publikácie,
produkčného stavu ani kauzalitu. Snapshoty sa môžu prekrývať a obsahovať rovnaké
epizódy; coverage preto treba čítať spolu s výsledkom. Skupiny bez spoločného
nenulového menovateľa sa do decompozície nezapočítavajú. Pri žiadnom prekrytí je
``decomposition`` null. Výstup obsahuje len agregáty, nie názvy športov, cesty,
časy extrakcie ani iné vstupné polia. Chyby sú zámerne generické a ohraničené.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from fractions import Fraction
import json
from pathlib import Path
import sys
from typing import Any


SCHEMA = "tools/identity_mix/1"
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_GROUPS = 10_000
OUTPUT_DIGITS = 12
# Percentuálne body; exact Fraction výpočet dopĺňa tolerancia pre čitateľný výstup.
SIGN_TOLERANCE_PP = Fraction(1, 10**12)
_INVALID = "Neplatný vstup."


class InputError(ValueError):
    """Generic input failure; deliberately contains no input values or paths."""


def _invalid() -> None:
    raise InputError(_INVALID)


def _count(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        _invalid()
    return value


def _group_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        _invalid()
    # Trim only for joining; the label is never emitted.
    return value.strip()


def _snapshot_mapping(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        _invalid()
    if "sport_stats" in payload:
        return payload
    nested = payload.get("snapshot")
    if isinstance(nested, Mapping) and "sport_stats" in nested:
        return nested
    bundle = payload.get("bundle")
    if isinstance(bundle, Mapping):
        nested = bundle.get("snapshot")
        if isinstance(nested, Mapping) and "sport_stats" in nested:
            return nested
    _invalid()


def parse_snapshot(payload: Any) -> dict[str, tuple[int, int]]:
    """Validate a snapshot and return ``group -> (verified, total)`` only."""
    snapshot = _snapshot_mapping(payload)
    rows = snapshot.get("sport_stats")
    if not isinstance(rows, (list, tuple)) or len(rows) > MAX_GROUPS:
        _invalid()
    result: dict[str, tuple[int, int]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            _invalid()
        name = _group_name(row.get("group"))
        if name in result:
            _invalid()
        verified = _count(row.get("n_identity_verified"))
        total = _count(row.get("n_all_2leg"))
        if verified < 0 or total < 0 or verified > total:
            _invalid()
        result[name] = (verified, total)
    return result


def load_snapshot(path: Path) -> dict[str, tuple[int, int]]:
    """Read one bounded local JSON file without reflecting its path or contents."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            _invalid()
        payload = json.loads(raw.decode("utf-8"))
    except InputError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        raise InputError(_INVALID) from None
    return parse_snapshot(payload)


def _parsed_groups(value: Any) -> dict[str, tuple[int, int]]:
    """Accept either a raw snapshot or the validated mapping returned above."""
    if isinstance(value, Mapping) and all(
        (
            isinstance(raw_counts, Mapping)
            and ("n_identity_verified" in raw_counts or "n_all_2leg" in raw_counts)
        )
        or (
            isinstance(raw_counts, (list, tuple))
            and len(raw_counts) == 2
            and all(
                isinstance(item, int) and not isinstance(item, bool)
                for item in raw_counts
            )
        )
        for raw_counts in value.values()
    ):
        result: dict[str, tuple[int, int]] = {}
        for raw_name, raw_counts in value.items():
            name = _group_name(raw_name)
            if name in result:
                _invalid()
            if isinstance(raw_counts, Mapping):
                verified = _count(raw_counts.get("n_identity_verified"))
                total = _count(raw_counts.get("n_all_2leg"))
            elif isinstance(raw_counts, (list, tuple)) and len(raw_counts) == 2:
                verified = _count(raw_counts[0])
                total = _count(raw_counts[1])
            else:
                _invalid()
            if verified < 0 or total < 0 or verified > total:
                _invalid()
            result[name] = (verified, total)
        return result
    return parse_snapshot(value)


def _totals(groups: Mapping[str, tuple[int, int]], names: Sequence[str] | None = None) -> tuple[int, int]:
    items = (groups[name] for name in names) if names is not None else groups.values()
    verified = 0
    total = 0
    for item_verified, item_total in items:
        verified += item_verified
        total += item_total
    return verified, total


def _scaled(value: Fraction | None, scale: int = 100) -> float | None:
    if value is None:
        return None
    rounded = round(float(value * scale), OUTPUT_DIGITS)
    return 0.0 if rounded == 0.0 else rounded


def _stats(groups: Mapping[str, tuple[int, int]], names: Sequence[str] | None = None) -> dict[str, Any]:
    verified, total = _totals(groups, names)
    rate = Fraction(verified, total) if total else None
    return {
        "n_identity_verified": verified,
        "n_all_2leg": total,
        "share_pct": _scaled(rate),
    }


def _rate(groups: Mapping[str, tuple[int, int]], names: Sequence[str] | None = None) -> Fraction | None:
    verified, total = _totals(groups, names)
    return Fraction(verified, total) if total else None


def _coverage(common_total: int, all_total: int) -> dict[str, Any]:
    share = Fraction(common_total, all_total) if all_total else None
    return {
        "common_n_all_2leg": common_total,
        "total_n_all_2leg": all_total,
        "coverage_pct": _scaled(share),
    }


def _sign(value: Fraction | None) -> int:
    if value is None or abs(value) <= SIGN_TOLERANCE_PP:
        return 0
    return 1 if value > 0 else -1


def _opposite(first: Fraction | None, second: Fraction | None) -> bool | None:
    if first is None or second is None:
        return None
    return _sign(first) * _sign(second) < 0


def decompose(before: Any, after: Any) -> dict[str, Any]:
    """Return aggregate before/after rates and the baseline-weighted decomposition.

    ``before`` and ``after`` may be raw snapshot payloads or mappings returned by
    :func:`parse_snapshot`. No group label is included in the returned object.
    """
    old = _parsed_groups(before)
    new = _parsed_groups(after)

    all_before_rate = _rate(old)
    all_after_rate = _rate(new)
    all_change = (
        all_after_rate - all_before_rate
        if all_before_rate is not None and all_after_rate is not None
        else None
    )
    all_before_verified, all_before_total = _totals(old)
    all_after_verified, all_after_total = _totals(new)

    common_names = [
        name for name in old
        if name in new and old[name][1] > 0 and new[name][1] > 0
    ]
    common_before_verified, common_before_total = _totals(old, common_names)
    common_after_verified, common_after_total = _totals(new, common_names)
    common_before_rate = _rate(old, common_names)
    common_after_rate = _rate(new, common_names)
    common_change = (
        common_after_rate - common_before_rate
        if common_before_rate is not None and common_after_rate is not None
        else None
    )

    decomposition: dict[str, Any] | None = None
    if common_names:
        # Fractions keep the identity exact; baseline weights are old n / old N.
        adjusted_after_rate = sum(
            (
                Fraction(old[name][1], common_before_total)
                * Fraction(new[name][0], new[name][1])
                for name in common_names
            ),
            Fraction(0),
        )
        within_rate = adjusted_after_rate - common_before_rate
        mix_rate = common_after_rate - adjusted_after_rate
        within_pp = within_rate * 100
        common_change_pp = common_change * 100
        all_change_pp = all_change * 100 if all_change is not None else None
        decomposition = {
            "adjusted_before_pct": _scaled(common_before_rate),
            "adjusted_after_pct": _scaled(adjusted_after_rate),
            "within_sport_pp": _scaled(within_rate),
            "sport_mix_pp": _scaled(mix_rate),
            "common_change_pp": _scaled(common_change),
            "sign_reversal": _opposite(common_change_pp, within_pp),
            "sign_reversal_all_group": _opposite(all_change_pp, within_pp),
        }

    return {
        "schema": SCHEMA,
        "mode": "offline-descriptive",
        "all_group": {
            "before": _stats(old),
            "after": _stats(new),
            "change_pp": _scaled(all_change),
        },
        "common_group": {
            "group_count": len(common_names),
            "before": _stats(old, common_names),
            "after": _stats(new, common_names),
            "change_pp": _scaled(common_change),
            "denominator_coverage": {
                "before": _coverage(common_before_total, all_before_total),
                "after": _coverage(common_after_total, all_after_total),
            },
        },
        "decomposition": decomposition,
        "limitations": [
            "Offline deskriptívna analýza sanitizovaných dát; nie je to overenie publikácie ani produkčného stavu.",
            "Snapshoty sa môžu prekrývať a obsahovať rovnaké epizódy; výsledok nie je kauzálny dôkaz.",
            "Decompozícia používa len spoločné skupiny s nenulovým menovateľom v oboch snapshote.",
            "sign_reversal porovnáva common-group surovú zmenu s within-sport zložkou; all-group flag je doplnkový.",
            "Bez siete, prihlásení, stávok a zmien konfigurácie; vstupné názvy a cesty sa nevypisujú.",
        ],
    }


def compare_snapshots(before: Any, after: Any) -> dict[str, Any]:
    """Parse two raw snapshot/bundle payloads and decompose their identity mix."""
    return decompose(parse_snapshot(before), parse_snapshot(after))


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # Do not let argparse reflect unknown arguments or other untrusted text.
        self.exit(2, "Chyba: neplatné argumenty; použite --help.\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="python3.13 -B tools/identity_mix.py",
        usage="%(prog)s PRED.json POTOM.json",
        description="Offline decompozícia podielu overenej identity do within-sport a sport-mix zložky.",
        epilog=(
            "Použitie: python3.13 -B tools/identity_mix.py PRED.json POTOM.json\n"
            "Význam: all_group je surový podiel; common_group a coverage používajú spoločné\n"
            "nenulové skupiny; decomposition používa baseline váhy na after mierach.\n"
            "within_sport_pp + sport_mix_pp = common_change_pp; hodnoty sú v percentuálnych bodoch.\n"
            "Obmedzenia: offline deskriptívny výstup, nie je to overenie publikácie; snapshoty sa môžu\n"
            "prekrývať. Bez prekrytia je decomposition null. Názvy športov a vstupné cesty sa nevypisujú."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )
    parser._positionals.title = "Argumenty"
    parser._optionals.title = "Voľby"
    parser.add_argument("-h", "--help", action="help", help="zobrazí túto nápovedu a skončí")
    parser.add_argument("before", metavar="PRED.json", help="sanitizovaný baseline snapshot alebo bundle")
    parser.add_argument("after", metavar="POTOM.json", help="sanitizovaný after snapshot alebo bundle")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        before = load_snapshot(args.before)
        after = load_snapshot(args.after)
        result = decompose(before, after)
        rendered = json.dumps(
            result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
        )
    except (InputError, OSError, ValueError, TypeError, ArithmeticError):
        sys.stderr.write("Chyba: neplatný alebo nečitateľný vstup.\n")
        return 2
    sys.stdout.write(rendered + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
