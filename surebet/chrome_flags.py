"""Shared Chromium launch flags for macOS Keychain isolation."""
from __future__ import annotations

import sys


def chrome_keychain_args(platform: str | None = None) -> list[str]:
    """Keep isolated Chromium profiles away from the macOS login Keychain.

    Chrome ignores ``--password-store=basic`` on macOS. Never add this switch
    to an authenticated persistent profile; Playwright already sets it by default.
    """
    return ["--use-mock-keychain"] if (sys.platform if platform is None else platform) == "darwin" else []
