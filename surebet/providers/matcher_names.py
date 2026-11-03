"""Jednoduchá normalizácia mena (bez diakritiky, malé písmená) – na porovnanie názvov riadkov trhu."""
import re
import unicodedata


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()
