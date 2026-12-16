"""Zdieľaný kontrakt priamych odkazov stávkoviek (`surebet-deeplink/1`, C13).

Jedna spoločná schéma schopností namiesto oddelených URL modelov pre každú stávkovku:
  - Úroveň 1 (`event_link`): priamy odkaz na presný zápas (primárna požiadavka; využíva existujúce `Fixture.url`).
  - Úroveň 2 (`market_link`): priamy odkaz na trh / obdobie / handicap / výber, ak ho zdroj preukázateľne podporuje.
  - Úroveň 3 (`prefill_betslip`): predvyplnenie výberu (a voliteľne vkladu) na tikete, ak existuje legitímny
    podporovaný mechanizmus – nikdy nepodáva stávku, nikdy neautomatizuje prihlásenie a nikdy nie je
    vystavené pre neoverenú arbitrážnu príležitosť (`verified=False`).

Bezpečnostné pravidlá:
  - Iba `https://` a explicitne povolené cieľové domény stávkovky.
  - Žiadne hádanie URL, žiadne tajomstvá/tokeny/session ID v odkazoch.
  - Nepodporované schopnosti sú vždy deklarované explicitne.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlparse

from .contract import Fixture, Market, Selection

SCHEMA = "surebet-deeplink/1"

FORBIDDEN_QUERY_KEYS = frozenset((
    "token", "access_token", "auth", "authorization", "sid", "session", "sessionid",
    "session_id", "jsessionid", "phpsessid", "cookie", "jwt", "apikey", "api_key",
    "password", "passwd", "pwd", "secret", "csrf", "xsrf",
))


@dataclass(frozen=True, slots=True)
class DeepLinkCapabilities:
    """Deklarácia schopností odkazov jednej stávkovky (vlastní príslušný bookmaker adaptér)."""

    bookmaker: str
    allowed_domains: tuple[str, ...]
    event_link: bool = False
    market_link: bool = False
    prefill_betslip: bool = False
    required_params: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "bookmaker": self.bookmaker,
            "allowed_domains": list(self.allowed_domains),
            "event_link": self.event_link,
            "market_link": self.market_link,
            "prefill_betslip": self.prefill_betslip,
            "required_params": list(self.required_params),
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class DeepLinkTarget:
    """Jeden vyhodnotený odkazový kontrakt pre nohu arbitráže (konzumuje Inspector UI)."""

    bookmaker: str
    native_event_id: str
    native_market_id: str | None = None
    native_selection_id: str | None = None
    event_url: str | None = None
    market_url: str | None = None
    betslip_url: str | None = None
    prefill_params: Mapping[str, str] = field(default_factory=dict)
    capabilities: DeepLinkCapabilities | None = None
    limitations: tuple[str, ...] = ()
    schema: str = SCHEMA

    @property
    def best_navigation_url(self) -> str | None:
        return self.market_url or self.event_url

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "bookmaker": self.bookmaker,
            "native_event_id": self.native_event_id,
            "native_market_id": self.native_market_id,
            "native_selection_id": self.native_selection_id,
            "event_url": self.event_url,
            "market_url": self.market_url,
            "betslip_url": self.betslip_url,
            "prefill_params": dict(self.prefill_params),
            "best_navigation_url": self.best_navigation_url,
            "capabilities": self.capabilities.as_dict() if self.capabilities else None,
            "limitations": list(self.limitations),
        }


# Predvolené konzervatívne schopnosti (Vlna 0): žiadne hádané URL, Tipsport obmedzený.
DEFAULT_CAPABILITIES: dict[str, DeepLinkCapabilities] = {
    "FortunaSK": DeepLinkCapabilities(
        bookmaker="FortunaSK",
        allowed_domains=("www.ifortuna.sk", "ifortuna.sk"),
        event_link=True,
        market_link=False,
        prefill_betslip=False,
        required_params=("native_event_id",),
        limitations=("market_link_unverified", "prefill_betslip_unverified"),
    ),
    "NikeSK": DeepLinkCapabilities(
        bookmaker="NikeSK",
        allowed_domains=("www.nike.sk", "nike.sk"),
        event_link=True,
        market_link=False,
        prefill_betslip=False,
        required_params=("native_event_id", "sports_slug"),
        limitations=("market_link_unverified", "prefill_betslip_unverified"),
    ),
    "Tipos": DeepLinkCapabilities(
        bookmaker="Tipos",
        allowed_domains=("tipkurz.etipos.sk", "www.etipos.sk", "etipos.sk"),
        event_link=True,
        market_link=False,
        prefill_betslip=False,
        required_params=("native_event_id",),
        limitations=("offline_verified_only", "market_link_unverified", "prefill_betslip_unverified"),
    ),
    "Synottip": DeepLinkCapabilities(
        bookmaker="Synottip",
        allowed_domains=("sport.synottip.sk", "www.synottip.sk", "synottip.sk"),
        event_link=False,
        market_link=False,
        prefill_betslip=False,
        limitations=("prematch_url_unverified", "deferred_iteration"),
    ),
    "Stake": DeepLinkCapabilities(
        bookmaker="Stake",
        allowed_domains=("stake.com", "www.stake.com"),
        event_link=True,
        market_link=False,
        prefill_betslip=False,
        limitations=("market_link_unverified", "prefill_betslip_unverified"),
    ),
    "DOXXbet": DeepLinkCapabilities(
        bookmaker="DOXXbet",
        allowed_domains=("www.doxxbet.sk", "doxxbet.sk"),
        event_link=False,
        market_link=False,
        prefill_betslip=False,
        limitations=("event_url_unverified", "deferred_iteration"),
    ),
    "TipsportSK": DeepLinkCapabilities(
        bookmaker="TipsportSK",
        allowed_domains=("www.tipsport.sk", "tipsport.sk"),
        event_link=False,
        market_link=False,
        prefill_betslip=False,
        limitations=("source_access_restricted",),
    ),
    "MonacoBetSK": DeepLinkCapabilities(
        bookmaker="MonacoBetSK",
        allowed_domains=("kurzy.monacobet.sk", "monacobet.sk", "ibet-monaco.dualsoft.bet"),
        event_link=False,
        market_link=False,
        prefill_betslip=False,
        limitations=("iframe_portal_only", "event_url_unverified", "prefill_betslip_unverified"),
    ),
}


def _host_allowed(host: str, allowed_domains: tuple[str, ...]) -> bool:
    h = host.lower().strip(".")
    for dom in allowed_domains:
        d = dom.lower().strip(".")
        if h == d or h.endswith("." + d):
            return True
    return False


def validate_bookmaker_url(url: str | None, allowed_domains: tuple[str, ...]) -> tuple[bool, str | None]:
    """Overí schému (`https`), cieľovú doménu a neprítomnosť prihlasovacích údajov či tokenov."""
    if not isinstance(url, str) or not url.strip():
        return False, "empty_url"
    raw = url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False, "invalid_characters"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False, "invalid_url"
    if parsed.scheme.lower() != "https":
        return False, f"disallowed_scheme:{parsed.scheme or 'none'}"
    if parsed.username is not None or parsed.password is not None:
        return False, "credentials_in_url"
    if not parsed.hostname or not _host_allowed(parsed.hostname, allowed_domains):
        return False, f"disallowed_domain:{parsed.hostname or 'none'}"
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() in FORBIDDEN_QUERY_KEYS:
            return False, f"forbidden_query_param:{key.lower()}"
    if parsed.fragment:
        for key, _ in parse_qsl(parsed.fragment, keep_blank_values=True):
            if key.lower() in FORBIDDEN_QUERY_KEYS:
                return False, f"forbidden_fragment_param:{key.lower()}"
    return True, None


def resolve_deep_link(fx: Fixture, bookmaker: str, *, market: Market | None = None,
                      selection: Selection | None = None, verified: bool = False,
                      capabilities: DeepLinkCapabilities | None = None) -> DeepLinkTarget:
    """Zostaví bezpečný, validovaný `DeepLinkTarget` z existujúcich polí kontraktu (`Fixture.url` a `extra`)."""
    caps = capabilities or DEFAULT_CAPABILITIES.get(bookmaker)
    limitations: list[str] = list(caps.limitations) if caps else ["unknown_bookmaker_capabilities"]

    if caps is None:
        return DeepLinkTarget(
            bookmaker=bookmaker,
            native_event_id=fx.id,
            native_market_id=market.id if market else None,
            native_selection_id=selection.id if selection else None,
            capabilities=None,
            limitations=tuple(limitations),
        )

    # Úroveň 1: priamy odkaz na zápas (primárne z existujúceho Fixture.url, nikdy hádané URL)
    event_url: str | None = None
    if caps.event_link:
        raw_ev = fx.url or (fx.extra.get("event_url") if isinstance(fx.extra, Mapping) else None)
        ok, why = validate_bookmaker_url(raw_ev, caps.allowed_domains)
        if ok:
            event_url = raw_ev.strip()
        elif raw_ev:
            limitations.append(f"event_url_rejected:{why}")
        else:
            limitations.append("event_url_missing")
    else:
        limitations.append("event_link_unsupported")

    # Úroveň 2: priamy odkaz na trh / výber (iba ak zdroj schopnosť deklaruje a dodal overený odkaz)
    market_url: str | None = None
    if caps.market_link:
        raw_mk = None
        if selection is not None and isinstance(selection.extra, Mapping):
            raw_mk = selection.extra.get("deep_link_url")
        if raw_mk is None and market is not None and isinstance(market.extra, Mapping):
            raw_mk = market.extra.get("deep_link_url")
        if raw_mk:
            ok, why = validate_bookmaker_url(raw_mk, caps.allowed_domains)
            if ok:
                market_url = raw_mk.strip()
            else:
                limitations.append(f"market_url_rejected:{why}")

    # Úroveň 3: predvyplnený tiket (NIKDY pre neoverené príležitosti a NIKDY bez deklarovanej podpory)
    betslip_url: str | None = None
    prefill_params: dict[str, str] = {}
    if caps.prefill_betslip:
        if not verified:
            limitations.append("unverified_opportunity_betslip_blocked")
        else:
            raw_bs = None
            raw_params: Any = None
            if selection is not None and isinstance(selection.extra, Mapping):
                raw_bs = selection.extra.get("betslip_url")
                raw_params = selection.extra.get("betslip_params")
            if raw_bs:
                ok, why = validate_bookmaker_url(raw_bs, caps.allowed_domains)
                if ok:
                    betslip_url = raw_bs.strip()
                else:
                    limitations.append(f"betslip_url_rejected:{why}")
            if isinstance(raw_params, Mapping):
                for k, v in raw_params.items():
                    ks = str(k)
                    if ks.lower() not in FORBIDDEN_QUERY_KEYS and isinstance(v, (str, int, float)):
                        prefill_params[ks] = str(v)

    return DeepLinkTarget(
        bookmaker=bookmaker,
        native_event_id=fx.id,
        native_market_id=market.id if market else None,
        native_selection_id=selection.id if selection else None,
        event_url=event_url,
        market_url=market_url,
        betslip_url=betslip_url,
        prefill_params=prefill_params,
        capabilities=caps,
        limitations=tuple(dict.fromkeys(limitations)),
    )
