"""Shared redaction for the surebet-ro read-only interface (broker, Inspector proxy, config export).

Defense in depth: the exposed sources were audited and contain no secrets; these patterns catch credentials that a
future log line, state file or API response might carry (headers, bearer tokens, URL parameters, secret-named JSON
or ENV keys, Telegram bot tokens, JWTs, URL userinfo, PEM private keys). JSON stays valid: only string values are
replaced.
"""
from __future__ import annotations

import re

MARK = "<redacted>"
SECRET_WORDS = (r"(?:token|secret|passw|pwd|\bpass\b|\bauth\b|cookie|authorization|api_?key|session_?id|\bsession\b|"
                r"\bsid\b|jsessionid|csrf|xsrf|bearer|private_?key|credential)")
SECRET_KEY_RE = re.compile(r"(?i)" + SECRET_WORDS)

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     "<redacted-private-key>"),
    # Cookie headers carry several `name=value; …` pairs: redact the whole value
    (re.compile(r"(?i)\b((?:set-)?cookie)(\"?'?\s*[:=]\s*\"?'?)([^\"'\r\n]+)"), r"\1\2" + MARK),
    # header-like `Name: value` / `"Name": "value"` / `Name=value`
    (re.compile(r"(?i)\b((?:proxy-)?authorization|x-[a-z0-9-]*(?:token|key|auth|secret|session|csrf|xsrf)[a-z0-9-]*)"
                r"(\"?'?\s*[:=]\s*\"?'?)(?!<redacted)([^\"'\r\n,;}]+)"), r"\1\2" + MARK),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + MARK),
    (re.compile(r"\bBasic\s+[A-Za-z0-9+/]{16,}={0,2}"), "Basic " + MARK),
    (re.compile(r"(?i)([?&;](?:access_token|refresh_token|id_token|token|api_?key|key|sid|session|sessionid|auth|"
                r"signature|password|passwd|pass|pwd|secret|jwt|csrf|csrftoken|csrf_token|_csrf|xsrf)=)[^&#\s\"'<>]+"),
     r"\1" + MARK),
    # JSON key containing a secret word with a non-empty string value
    (re.compile(r"(?i)(\"[^\"\\]*" + SECRET_WORDS + r"[^\"\\]*\"\s*:\s*)\"(?:[^\"\\]|\\.)+\""), r'\1"' + MARK + '"'),
    # … or a long numeric value (short numbers such as a rate limiter's "tokens": 3.5 stay)
    (re.compile(r"(?i)(\"[^\"\\]*" + SECRET_WORDS + r"[^\"\\]*\"\s*:\s*)-?\d{8,}\b"), r'\1"' + MARK + '"'),
    # Python-repr style dict entries: 'token': 'value'
    (re.compile(r"(?i)('[^'\\]*" + SECRET_WORDS + r"[^'\\]*'\s*:\s*)'(?:[^'\\]|\\.)+'"), r"\1'" + MARK + "'"),
    # assignments KEY=VALUE / key=value with secret-like names (any case); short plain numbers stay
    (re.compile(r"(?i)\b([A-Z0-9_.-]*(?:TOKEN|SECRET|PASSW|PWD|API_?KEY|COOKIE|PRIVATE_?KEY|CREDENTIAL|CSRF|XSRF|"
                r"SESSION_?ID|JSESSIONID)[A-Z0-9_.-]*\s*=\s*)(?!<redacted)(?!\d{1,7}(?:\.\d+)?(?![^\s\"'&;,]))"
                r"[^\s\"'&;,]+"), r"\1" + MARK),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), "<redacted-telegram-token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{4,}"), "<redacted-jwt>"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,15}://)[^/\s:@\"'<>]+:[^/\s@\"'<>]+@"), r"\1" + MARK + "@"),
]
TRIGGER = re.compile(r"(?i)token|secret|passw|pwd|pass|auth|cookie|bearer|basic\s|api_?key|session|sid|key=|signature=|"
                     r"csrf|xsrf|jwt|eyJ|PRIVATE KEY|credential|://[^/\s\"'<>]*@|\d{6,12}:[A-Za-z0-9_-]{30}")


def redact(text: str) -> str:
    for rx, repl in _PATTERNS:
        text = rx.sub(repl, text)
    return text


def scrub(text: str) -> str:
    """redact() only when a cheap single-pass trigger matches (keeps bulk output fast)."""
    return redact(text) if TRIGGER.search(text) else text


def secret_key(name: str) -> bool:
    return bool(SECRET_KEY_RE.search(name))


def _self_test() -> None:
    cases = {
        "Authorization: Bearer abcdefghijkl": "abcdefghijkl",
        '{"Authorization": "Bearer abcdefghijklmn", "ok": 1}': "abcdefghijklmn",
        "X-Ingest-Token: 0123456789abcdef0123": "0123456789abcdef0123",
        '{"X-Odds-Token":"sekret-hodnota-123"}': "sekret-hodnota-123",
        "GET https://x.sk/api?a=1&token=tajne123&b=2": "tajne123",
        '{"api_key": "kluc-123"}': "kluc-123",
        "{'password': 'heslo123'}": "heslo123",
        "CDP_INGEST_TOKEN=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "bot 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawZ end": "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawZ",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJl x": "c2lnbmF0dXJl",
        "https://user:pa55word@host/x": "pa55word",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----": "AAAA",
        "Cookie: sid=abcdef123; other=1": "abcdef123",
        "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==": "dXNlcjpwYXNzd29yZDEyMw",
        # gaps found by the independent review
        "Cookie: a=1; session=REALSESSIONVALUE99; c=3": "REALSESSIONVALUE99",
        '{"headers": {"Cookie": "a=1; sid=COOKIESID123456; x=2"}}': "COOKIESID123456",
        '{"auth": "SECRETAUTH123"}': "SECRETAUTH123",
        '{"sid": "SECRETSID123"}': "SECRETSID123",
        '{"session": "SECRETSESSION123"}': "SECRETSESSION123",
        '{"pass": "SECRETPASS123"}': "SECRETPASS123",
        '{"token": 123456789012}': "123456789012",
        "/x?pwd=SECRETPWD123": "SECRETPWD123",
        "cdp_ingest_token=abcdefgh12345678": "abcdefgh12345678",
        "Cdp_Ingest_Token=abcdefgh87654321": "abcdefgh87654321",
        "csrftoken=abcd1234secretvalue": "abcd1234secretvalue",
        "X-CSRF-Token: csrfsecret123456": "csrfsecret123456",
    }
    for sample, secret in cases.items():
        for fn in (redact, scrub):
            got = fn(sample)
            assert secret not in got, (fn.__name__, sample, got)
    keep = ('{"tokens": 3.5, "rate": 1.2, "input_digest": "8f3a9c0d1e2f", "bk": "NikeSK", "key": "h2h|home", '
            '"author": "x", "passes": 2, "session_state": "ok"} basic statistics computed for the token bucket tokens=3.5')
    assert redact(keep) == keep, redact(keep)
    import json
    json.loads(redact('{"session_id": "abc\\"def", "n": [1, 2], "headers": {"Cookie": "a=b"}}'))


if __name__ == "__main__":
    _self_test()
    print("rolib self-test ok")
