"""Chance (https://www.chance.sk) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.

Chance.sk je druhý kanál rovnakej platformy ako Tipsport (rodina `Tipsport`): overené naživo
25. 12. 2026 – zhodných 1043/1043 ID zápasov v zozname a 923/923 buniek kurzu v párovom detaile
(VERIFICATION.md). Engine preto ChanceSK a TipsportSK nikdy nespária proti sebe (rovnaká rodina)
a čerstvé kurzy Chance držia rodinný slot, keď zber Tipsportu nestíha. Adaptér nahrádza starší
PulseScore zdroj rovnakej identity (`pulsescore:chance`).

Meno identity `ChanceSK` je kanonické: rovnaké ho vedie centrálny register `surebet/source_budgets.json`
(kde má chance statické veto `active_restriction: "denied_403"` – default OFF, kým sa veto nezmení
revidovanou zmenou registra) aj Inspector. Legacy PulseScore identita „Chance“ ostáva v
`providers.LEGACY_FAMILIES` pre staré dáta.
"""
from ...ingestion.registry import BookmakerInfo

INFO = BookmakerInfo(key="chance", bookmaker="ChanceSK", family="Tipsport", site="https://www.chance.sk",
                     prematch=True, live=False, replaces=("pulsescore:chance",))
