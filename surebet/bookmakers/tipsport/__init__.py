"""Tipsport SK (tipsport.sk) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento súbor musí ostať ľahký: register ho importuje pri štarte scannera len kvôli `INFO`.

Tipsport je dosiahnuteľný len z bežnej Chrome karty (`surebet/tipsport_feed`), preto zber vlastní
receiver na 127.0.0.1:8765 a ten vystaví kontrakt na `/odds/v1`; scanner ho číta ako vzdialený zdroj.
`replaces` vypne starý LIVE provider scannera, ktorý čítal jeho neštandardný `/snapshot`.
"""
from ...ingestion.adapter import BookmakerInfo

INFO = BookmakerInfo(
    key="tipsport", bookmaker="TipsportSK", family="Tipsport", site="https://www.tipsport.sk",
    prematch=True, live=True, replaces=("provider:tipsport-sk-live",),
)
