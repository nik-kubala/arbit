#!/usr/bin/env bash
# Prísny fail-closed preflight validátor pre prefill_proxy v Surebet Phase B (AGENTS.md §5.2).
#
# Zásady:
# - Akýkoľvek chýbajúci, prázdny, neplatný, DIRECT alebo world/group-readable proxy konfig => nenulový exit (STOP).
# - SUREBET_PHASE_B_ALLOW_DIRECT musí byť 0; PREFILL_PROXY_FAIL_CLOSED musí byť 1.
# - Nikdy nevypisuje prihlasovacie údaje (username/password) do stdout ani stderr (AGENTS.md §13).
set -euo pipefail

PY="${PHASE_B_PYTHON:-python3}"
CONFIG_PATH=""
PROXY_URL=""
REQUIRE_BOOKMAKERS=""
REQUIRE_BOOKMAKERS_SET=0
ALLOW_LOOPBACK_PROXY_FOR_TEST=0

usage() {
  cat >&2 <<'EOF'
Použitie: phase-b-proxy-guard.sh [--config PATH] [--url URL] [--require-bookmakers CSV] [--allow-loopback-proxy-for-test]
  --config PATH                    Cesta k proxy.json alebo .env súboru (povinné práva 0600 alebo 0400, bez symlinku).
  --url URL                        Explicitná proxy URL na overenie (alternatíva/doplnok k --config / PREFILL_PROXY_URL; zakázané s --require-bookmakers).
  --require-bookmakers CSV         Zoznam povinných stávkových kancelárií v proxy.json (vyžaduje JSON --config, nie .env/--url/PREFILL_PROXY_URL).
  --allow-loopback-proxy-for-test  Testovací opt-in pre loopback proxy (127.0.0.1/localhost/::1); v produkcii zakázané.
  -h, --help                       Zobrazí túto nápovedu.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --config)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --config." >&2; exit 2; }
      CONFIG_PATH="$2"; shift 2 ;;
    --config=*)
      CONFIG_PATH="${1#*=}"; shift ;;
    --url)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --url." >&2; exit 2; }
      PROXY_URL="$2"; shift 2 ;;
    --url=*)
      PROXY_URL="${1#*=}"; shift ;;
    --require-bookmakers)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --require-bookmakers." >&2; exit 2; }
      REQUIRE_BOOKMAKERS="$2"; REQUIRE_BOOKMAKERS_SET=1; shift 2 ;;
    --require-bookmakers=*)
      REQUIRE_BOOKMAKERS="${1#*=}"; REQUIRE_BOOKMAKERS_SET=1; shift ;;
    --allow-loopback-proxy-for-test)
      ALLOW_LOOPBACK_PROXY_FOR_TEST=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Neznámy argument: $1" >&2; usage; exit 2 ;;
  esac
done

exec "$PY" - "$CONFIG_PATH" "$PROXY_URL" "$REQUIRE_BOOKMAKERS" "$REQUIRE_BOOKMAKERS_SET" "$ALLOW_LOOPBACK_PROXY_FOR_TEST" <<'PYEOF'
import ipaddress
import json
import os
import re
import stat
import sys
from urllib.parse import unquote, urlsplit

config_arg, url_arg, req_books_arg, req_books_set_raw, allow_loopback_raw = sys.argv[1:6]
req_books_set = req_books_set_raw == "1"
allow_loopback = allow_loopback_raw == "1"

MAX_CONFIG_BYTES = 65536
HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FORBIDDEN_LITERALS = frozenset({"", "direct", "none", "null", "off", "false", "disabled", "no-proxy", "noproxy"})
PLACEHOLDER_MARKERS = ("<redacted", "change_me", "changeme", "replace_me", "replaceme", "example-proxy")
LOOPBACK_BYPASS_ALLOWED = frozenset({"", "127.0.0.1", "localhost", "::1"})
FORBIDDEN_WILDCARD_KEYS = frozenset({"default", "_default", "*"})
FORBIDDEN_PRIVATE_NETWORKS = (
    ipaddress.IPv4Network((10 << 24, 8)),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
)


def fail(msg: str, code: int = 10) -> None:
    print(f"PROXY-GUARD FAIL-CLOSED: {msg}", file=sys.stderr)
    raise SystemExit(code)


def unique_keys(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicitný kľúč v JSON konfigurácii")
    return obj


def check_not_placeholder(text: str, field: str) -> None:
    low = text.lower()
    for marker in PLACEHOLDER_MARKERS:
        if marker in low:
            fail(f"pole {field} obsahuje neupravenú šablónovú hodnotu ({marker}...)")


def validate_ip_address(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    effective_ip = (
        ip_obj.ipv4_mapped
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None
        else ip_obj
    )
    if effective_ip.is_unspecified or (
        isinstance(effective_ip, ipaddress.IPv4Address) and (int(effective_ip) >> 24) == 0
    ):
        fail("zakázaná nešpecifikovaná adresa proxy hostiteľa")
    if effective_ip.is_loopback:
        if allow_loopback:
            return
        fail("zakázaná loopback adresa proxy hostiteľa (v testoch vyžaduje --allow-loopback-proxy-for-test)")
    if effective_ip.is_link_local or effective_ip.is_multicast:
        fail("zakázaná link-local alebo multicast adresa proxy hostiteľa")
    for net in FORBIDDEN_PRIVATE_NETWORKS:
        if effective_ip.version == net.version and effective_ip in net:
            fail("zakázaná privátna (RFC1918/ULA/CGNAT) adresa proxy hostiteľa")


def validate_host(host: str) -> str:
    if not isinstance(host, str) or not host.strip():
        fail("chýba názov hostiteľa proxy")
    cleaned = host.strip()
    if cleaned.lower() in FORBIDDEN_LITERALS:
        fail("zakázaný názov hostiteľa proxy (DIRECT/prázdna hodnota)")
    check_not_placeholder(cleaned, "host")

    low_host = cleaned.rstrip(".").lower()
    if low_host == "localhost" or low_host.endswith(".localhost") or low_host in ("ip6-localhost", "ip6-loopback"):
        if allow_loopback and low_host == "localhost":
            return cleaned
        fail("zakázaný loopback hostiteľ proxy (localhost; v testoch vyžaduje --allow-loopback-proxy-for-test)")

    if cleaned.startswith("[") and cleaned.endswith("]"):
        inner = cleaned[1:-1]
        try:
            ip = ipaddress.ip_address(inner)
        except ValueError:
            fail("neplatná IPv6 adresa proxy hostiteľa")
        validate_ip_address(ip)
        return f"[{inner}]"
    try:
        ip = ipaddress.ip_address(cleaned)
        validate_ip_address(ip)
        return f"[{cleaned}]" if ":" in cleaned else cleaned
    except ValueError:
        pass

    labels = cleaned.rstrip(".").split(".")
    if labels and all(lbl and (lbl.isdigit() or lbl.lower().startswith("0x")) for lbl in labels):
        fail("neplatný číselný formát IP adresy proxy hostiteľa")

    if not HOST_RE.match(cleaned):
        fail("neplatné znaky v názve proxy hostiteľa")
    return cleaned


def validate_credentials(user, password) -> bool:
    if user is None or password is None:
        fail("proxy vyžaduje autentifikáciu (username aj password sú povinné)")
    if not isinstance(user, str) or not isinstance(password, str) or not user.strip() or not password:
        fail("prázdne prihlasovacie údaje proxy (username aj password sú povinné)")
    check_not_placeholder(user, "username")
    check_not_placeholder(password, "password")
    if ":" in user:
        fail("username proxy nesmie obsahovať dvojbodku")
    if any(ord(c) < 32 or ord(c) == 127 for c in user + password):
        fail("prihlasovacie údaje proxy obsahujú riadiace znaky")
    return True


def validate_proxy_url(raw: str, label: str) -> str:
    if not isinstance(raw, str):
        fail(f"{label}: očakávaný reťazec proxy URL")
    stripped = raw.strip()
    if stripped.lower() in FORBIDDEN_LITERALS:
        fail(f"{label}: DIRECT / prázdna proxy hodnota je prísne zakázaná")
    if re.search(r"[\s\x00-\x1f]|%(?![0-9a-fA-F]{2})", stripped):
        fail(f"{label}: neplatné znaky alebo neplatné percent-kódovanie v proxy URL")
    parsed = urlsplit(stripped)
    if parsed.scheme not in ("http", "https"):
        fail(f"{label}: podporované sú iba schémy http alebo https (žiadne direct ani nepodporované protokoly)")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        fail(f"{label}: proxy URL nesmie obsahovať cestu, query ani fragment")
    try:
        port = parsed.port
    except ValueError:
        fail(f"{label}: neplatný port v proxy URL")
    if type(port) is not int or not (1 <= port <= 65535):
        fail(f"{label}: chýba alebo je neplatný port (1..65535)")
    host = validate_host(parsed.hostname or "")
    try:
        user = unquote(parsed.username, errors="strict") if parsed.username is not None else None
        password = unquote(parsed.password, errors="strict") if parsed.password is not None else None
    except UnicodeDecodeError:
        fail(f"{label}: neplatné UTF-8 kódovanie prihlasovacích údajov")
    has_auth = validate_credentials(user, password)
    return f"{parsed.scheme}://{host}:{port} (auth={'yes' if has_auth else 'no'})"


def validate_proxy_entry(val, label: str) -> str:
    if val is None:
        fail(f"{label}: null / DIRECT smerovanie je prísne zakázané")
    if isinstance(val, str):
        return validate_proxy_url(val, label)
    if isinstance(val, dict):
        allowed = {"mode", "type", "scheme", "host", "port", "username", "password"}
        extra = set(val.keys()) - allowed
        if extra:
            fail(f"{label}: nepovolené polia v proxy objekte: {sorted(extra)}")
        if "mode" in val:
            mode_val = val["mode"]
            if not isinstance(mode_val, str) or mode_val.strip().lower() != "proxy":
                fail(f"{label}: pole 'mode' musí byť výhradne 'proxy' (DIRECT zakázané)")
        type_val = val.get("type")
        scheme_val = val.get("scheme")
        if type_val is not None and scheme_val is not None and type_val != scheme_val:
            fail(f"{label}: konfliktné polia 'type' a 'scheme'")
        scheme = type_val if type_val is not None else scheme_val
        if not isinstance(scheme, str) or scheme.lower() in FORBIDDEN_LITERALS or scheme not in ("http", "https"):
            fail(f"{label}: pole 'type'/'scheme' musí byť 'http' alebo 'https' (DIRECT zakázané)")
        host = validate_host(val.get("host", ""))
        port = val.get("port")
        if type(port) is not int or not (1 <= port <= 65535):
            fail(f"{label}: pole 'port' musí byť celé číslo 1..65535")
        has_auth = validate_credentials(val.get("username"), val.get("password"))
        return f"{scheme}://{host}:{port} (auth={'yes' if has_auth else 'no'})"
    fail(f"{label}: nepodporovaný formát záznamu proxy")


def read_strict_secret_file(path: str) -> bytes:
    if not path:
        fail("prázdna cesta ku konfiguračnému súboru proxy")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        fail(f"konfiguračný súbor proxy '{path}' neexistuje, je symlink alebo sa nedá otvoriť ({exc.strerror})")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            fail(f"'{path}' nie je obyčajný súbor")
        mode = stat.S_IMODE(info.st_mode)
        if mode not in (0o600, 0o400):
            fail(f"nebezpečné práva '{path}': {oct(mode)} (vyžadované výhradne 0600 alebo 0400)")
        if info.st_size == 0:
            fail(f"konfiguračný súbor proxy '{path}' je prázdny")
        if info.st_size > MAX_CONFIG_BYTES:
            fail(f"konfiguračný súbor proxy '{path}' prekračuje limit {MAX_CONFIG_BYTES} bajtov")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_CONFIG_BYTES + 1)
        if len(raw) == 0:
            fail(f"konfiguračný súbor proxy '{path}' je prázdny")
        if len(raw) > MAX_CONFIG_BYTES:
            fail(f"konfiguračný súbor proxy '{path}' prekračuje limit {MAX_CONFIG_BYTES} bajtov")
        return raw
    finally:
        if fd >= 0:
            os.close(fd)


def parse_env_file(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            fail(f"neplatný riadok {lineno} v env súbore")
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            fail(f"neplatný názov premennej na riadku {lineno} v env súbore")
        if key in values:
            fail(f"duplicitný kľúč '{key}' v env súbore (riadok {lineno})")
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


# 1. Kontrola globálnych fail-closed príznakov z prostredia.
allow_direct = os.environ.get("SUREBET_PHASE_B_ALLOW_DIRECT", "0").strip()
if allow_direct != "0":
    fail(f"SUREBET_PHASE_B_ALLOW_DIRECT={allow_direct!r} — DIRECT fallback je prísne zakázaný (musí byť 0)")

fail_closed = os.environ.get("PREFILL_PROXY_FAIL_CLOSED", "1").strip()
if fail_closed != "1":
    fail(f"PREFILL_PROXY_FAIL_CLOSED={fail_closed!r} — musí byť 1")

relay_host = os.environ.get("PREFILL_PROXY_RELAY_HOST", "127.0.0.1").strip()
if relay_host != "127.0.0.1":
    fail(f"PREFILL_PROXY_RELAY_HOST={relay_host!r} — relay smie počúvať iba na 127.0.0.1")

# Zákaz obídenia proxy cez NO_PROXY=* alebo HTTP_PROXY=direct.
for env_name in ("NO_PROXY", "no_proxy"):
    raw_np = os.environ.get(env_name, "").strip()
    if raw_np:
        tokens = [t.strip().lower() for t in raw_np.split(",") if t.strip()]
        if any(t not in LOOPBACK_BYPASS_ALLOWED for t in tokens):
            fail(f"{env_name} obsahuje ne-loopback výnimku, ktorá by obišla proxy")

for env_name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    raw_p = os.environ.get(env_name, "").strip()
    if raw_p and raw_p.lower() in FORBIDDEN_LITERALS:
        fail(f"{env_name} je nastavené na zakázanú hodnotu DIRECT/none")

# 2. Určenie zdrojov konfigurácie proxy a povinných stávkových kancelárií.
effective_config = config_arg or (
    ""
    if url_arg
    else (
        os.environ.get("PREFILL_PROXY_CONFIG", "").strip()
        or os.environ.get("PHASE_B_PROXY_CONFIG", "").strip()
    )
)
effective_url = url_arg or os.environ.get("PREFILL_PROXY_URL", "").strip()
effective_req_books = req_books_arg if req_books_set else os.environ.get("PHASE_B_BOOKMAKERS", "").strip()

if req_books_set and not [b.strip() for b in req_books_arg.split(",") if b.strip()]:
    fail("--require-bookmakers nesmie byť prázdny zoznam")

if not effective_config and not effective_url:
    fail("nie je zadaný ani --config/PREFILL_PROXY_CONFIG/PHASE_B_PROXY_CONFIG ani --url/PREFILL_PROXY_URL")

if effective_req_books:
    if url_arg:
        fail("--require-bookmakers / PHASE_B_BOOKMAKERS nemožno použiť s --url (vyžaduje per-bookmaker proxy.json)")
    if not effective_config:
        fail("--require-bookmakers / PHASE_B_BOOKMAKERS vyžaduje per-bookmaker proxy.json (--config), nie PREFILL_PROXY_URL")

sanitized_routes: list[str] = []
json_config_validated = False

if effective_config:
    raw_bytes = read_strict_secret_file(effective_config)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        fail(f"'{effective_config}' nie je platné UTF-8")
    stripped_text = text.lstrip()
    if stripped_text.startswith("{"):
        try:
            data = json.loads(text, object_pairs_hook=unique_keys)
        except json.JSONDecodeError as exc:
            fail(f"neplatný JSON v '{effective_config}' (riadok {exc.lineno})")
        except ValueError as exc:
            fail(f"neplatný JSON v '{effective_config}': {exc}")
        if not isinstance(data, dict) or not data:
            fail(f"'{effective_config}' musí obsahovať neprázdny JSON objekt trás")
        for key, value in data.items():
            if not isinstance(key, str) or not key.strip():
                fail("proxy.json obsahuje prázdny kľúč stávkovej kancelárie")
            if key.strip().lower() in FORBIDDEN_WILDCARD_KEYS:
                fail(
                    f"zakázaný wildcard kľúč '{key}' v proxy.json — každá stávková kancelária musí mať nezávislý záznam"
                )
            summary = validate_proxy_entry(value, f"route[{key}]")
            sanitized_routes.append(f"{key}={summary}")
        if effective_req_books:
            required = [b.strip() for b in effective_req_books.split(",") if b.strip()]
            missing = [b for b in required if b not in data]
            if missing:
                fail(f"chýbajú nezávislé proxy záznamy pre stávkové kancelárie: {', '.join(missing)}")
        json_config_validated = True
    else:
        if effective_req_books:
            fail("--require-bookmakers / PHASE_B_BOOKMAKERS vyžaduje per-bookmaker proxy.json, nie .env súbor")
        env_map = parse_env_file(text)
        if env_map.get("SUREBET_PHASE_B_ALLOW_DIRECT", "0") != "0":
            fail("env súbor povoľuje SUREBET_PHASE_B_ALLOW_DIRECT != 0")
        if env_map.get("PREFILL_PROXY_FAIL_CLOSED", "1") != "1":
            fail("env súbor vypína PREFILL_PROXY_FAIL_CLOSED != 1")
        file_url = env_map.get("PREFILL_PROXY_URL", "")
        if not file_url:
            fail(f"env súbor '{effective_config}' neobsahuje neprázdne PREFILL_PROXY_URL")
        summary = validate_proxy_url(file_url, "env[PREFILL_PROXY_URL]")
        sanitized_routes.append(f"env={summary}")

if effective_req_books and not json_config_validated:
    fail("--require-bookmakers / PHASE_B_BOOKMAKERS vyžaduje platný per-bookmaker proxy.json")

if effective_url:
    summary = validate_proxy_url(effective_url, "PREFILL_PROXY_URL")
    sanitized_routes.append(f"url={summary}")

print(
    "PROXY-GUARD OK: fail_closed=1 allow_direct=0 relay_host=127.0.0.1 routes=["
    + ", ".join(sanitized_routes)
    + "]"
)
PYEOF
