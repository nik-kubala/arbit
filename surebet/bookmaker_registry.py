"""Read-only views of package INFO for session, proxy and ledger consumers."""
from functools import lru_cache
import logging
import os
from pathlib import Path
from types import MappingProxyType
from urllib.parse import unquote, urlsplit

from .ingestion.registry import session_aliases, sessions

_SESSIONS = sessions()
BOOK_KEYS = MappingProxyType({i.bookmaker: i.key for i in _SESSIONS})
SESSION_BOOKS = tuple(BOOK_KEYS)
ACCOUNT_ACCESS_STOPS = frozenset(i.bookmaker for i in _SESSIONS if i.session.account_access_stopped)
ACCOUNT_STOP_DIR = Path("/etc/surebet-account-stops")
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


def _account_host(host: str) -> str:
    return unquote(host, errors="strict").encode("idna").decode("ascii").lower().rstrip(".")


_ACCOUNT_DOMAINS = MappingProxyType({
    i.bookmaker: frozenset(_account_host(domain) for domain in
                           i.session.account_stop_domains + i.session.top_origin_hosts)
    | {_account_host(urlsplit(urls[i.bookmaker]).hostname or "") for urls in (LOGIN_URLS, PROBE_URLS, BROKER_URLS)}
    for i in _SESSIONS
})


@lru_cache(maxsize=1)
def _warn_stop_directory() -> None:
    # One bounded diagnostic per process. Never include a path or exception.
    logging.getLogger(__name__).warning("account_stop_directory_unavailable")


def _marker_stopped(key: str) -> bool:
    # /etc is trusted. Pin the optional directory itself without following a
    # symlink; lstat of the leaf alone follows a redirected parent.
    try:
        fd = os.open(ACCOUNT_STOP_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        try:
            os.stat(key, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            # A directory replaced while we checked it cannot prove absence.
            if not os.path.samestat(os.fstat(fd), ACCOUNT_STOP_DIR.lstat()):
                raise OSError
            return False
        return True
    finally:
        os.close(fd)


def account_access_stopped(bookmaker: str, *additional_checks) -> bool:
    """Recheck at admission. Runtime markers and optional vetoes can only narrow account access."""
    if not isinstance(bookmaker, str) or bookmaker not in BOOK_KEYS or bookmaker in ACCOUNT_ACCESS_STOPS:
        return True
    try:
        if _marker_stopped(BOOK_KEYS[bookmaker]):
            return True
    except (OSError, AttributeError, NotImplementedError, ValueError):
        _warn_stop_directory()
        return True
    try:
        return any(check(bookmaker) is not False for check in additional_checks if check is not None)
    except Exception:
        return True


def account_destination_stopped(url: object) -> bool:
    """A different book's slot must not be used to navigate to a stopped account."""
    if not url or url == "about:blank":
        return False
    try:
        target = urlsplit(str(url).replace("\\", "/"))
        host = _account_host(target.hostname or "")
    except (ValueError, UnicodeError):
        return True
    if not host or target.scheme not in ("http", "https"):
        return True
    return any(account_access_stopped(book) for book, domains in _ACCOUNT_DOMAINS.items()
               if any(d and (host == d or host.endswith("." + d)) for d in domains))


def account_navigation_stopped(bookmaker: str, url: object) -> bool:
    """Check both the account owning the profile and the requested destination."""
    return account_access_stopped(bookmaker) or account_destination_stopped(url)
