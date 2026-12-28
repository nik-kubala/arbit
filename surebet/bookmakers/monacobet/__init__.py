"""MonacoBetSK (https://kurzy.monacobet.sk/kurzy) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.registry import BookmakerInfo, SessionInfo

INFO = BookmakerInfo(
    collector_mode="native",
    key="monacobet", bookmaker="MonacoBetSK", family="PERIX", site="https://kurzy.monacobet.sk/kurzy",
    prematch=True, live=False, replaces=(),
    session=SessionInfo(
        account_access_stopped=True,
        account_stop_domains=("monacobet.sk", "ibet-monaco.dualsoft.bet"),
        top_origin_hosts=("kurzy.monacobet.sk",),
        order=7, sk=True, adapter_approved=True, warm_order=5,
    ),
)
