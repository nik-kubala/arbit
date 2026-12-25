"""Stable session order and public bookmaker identifiers. Grants no execution rights."""
from types import MappingProxyType


BOOK_KEYS = MappingProxyType({
    "FortunaSK": "fortuna",
    "NikeSK": "nike",
    "Tipos": "tipos",
    "TipsportSK": "tipsport",
    "Synottip": "synottip",
    "Stake": "stake",
    "MonacoBetSK": "monacobet",
})
SESSION_BOOKS = tuple(BOOK_KEYS)
SK_BOOKS = tuple(book for book in SESSION_BOOKS if book != "Stake")
DISPLAY_NAMES = MappingProxyType({
    book: "SYNOTtip" if book == "Synottip" else book for book in SESSION_BOOKS
})
