"""Offline regresie validačného prostredia: python -m surebet.fortuna_validation.tests."""
from __future__ import annotations


def run() -> None:
    from . import tests_source, tests_compare, tests_runner, tests_web, tests_transport, tests_browser_guard, tests_browser
    tests_source.run()
    tests_transport.run()
    tests_compare.run()
    tests_browser_guard.run()
    tests_runner.run()
    tests_web.run()
    tests_browser.run()
    print('Fortuna validation: všetky offline regresie prešli')


if __name__ == '__main__':
    run()
