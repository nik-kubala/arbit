"""Read-only views of package INFO for session, proxy and ledger consumers."""
from types import MappingProxyType

from .ingestion.registry import session_aliases, sessions

_SESSIONS = sessions()
BOOK_KEYS = MappingProxyType({i.bookmaker: i.key for i in _SESSIONS})
SESSION_BOOKS = tuple(BOOK_KEYS)
SK_BOOKS = tuple(i.bookmaker for i in _SESSIONS if i.session.sk)
EXECUTION_ROLES = MappingProxyType({i.bookmaker: i.session.execution_role for i in _SESSIONS})
APPROVED_ADAPTERS = frozenset(book for book, role in EXECUTION_ROLES.items() if role != "FORBIDDEN")
DIRECT_EGRESS_ALLOWED_BOOKMAKERS = frozenset(i.bookmaker for i in _SESSIONS if i.session.allow_explicit_direct)
HEADED_LINUX = frozenset(i.bookmaker for i in _SESSIONS if i.session.headed_linux)
TOP_ORIGIN_HOSTS = MappingProxyType({i.bookmaker: frozenset(i.session.top_origin_hosts)
                                     for i in _SESSIONS if i.session.top_origin_hosts})
DISPLAY_NAMES = MappingProxyType({i.bookmaker: i.session.label or i.bookmaker for i in _SESSIONS})
SHORT_NAMES = MappingProxyType({i.bookmaker: i.session.short_name or i.bookmaker.removesuffix("SK") for i in _SESSIONS})
CHROME_ALIASES = MappingProxyType(session_aliases(chrome=True))
LEGACY_ALIASES = MappingProxyType(session_aliases())
LEDGER_V1 = tuple(sorted((i for i in _SESSIONS if i.session.ledger_v1_order is not None),
                         key=lambda i: i.session.ledger_v1_order))

# The VNC login page, session check and execution start page may differ.
LOGIN_URLS = MappingProxyType({i.bookmaker: i.session.login_url or i.site for i in _SESSIONS})
PROBE_URLS = MappingProxyType({i.bookmaker: i.session.probe_url or LOGIN_URLS[i.bookmaker] for i in _SESSIONS})
BROKER_URLS = MappingProxyType({i.bookmaker: i.session.broker_url or PROBE_URLS[i.bookmaker] for i in _SESSIONS})
WARM_SESSIONS = tuple(sorted((i for i in _SESSIONS if i.session.warm_order is not None),
                             key=lambda i: i.session.warm_order))
