"""Rýchle testy: python -m surebet.tests"""
from .arbitrage import calc_stakes
from .matcher import similarity


def run():
    # Hodnoty zo screenshotov BetBurger bota
    p, s = calc_stakes([2.375, 1.86], 100)
    assert round(p, 2) == 4.31 and s == [43.92, 56.08], (p, s)
    p, s = calc_stakes([2.62, 1.85], 100)
    assert round(p, 2) == 8.43 and s == [41.39, 58.61], (p, s)
    p, s = calc_stakes([2.2, 2.73], 100)
    assert round(p, 2) == 21.83 and s == [55.38, 44.62], (p, s)
    # Žiadna arbitráž
    p, _ = calc_stakes([1.9, 1.9], 100)
    assert p < 0
    # Párovanie mien
    assert similarity("Sardo, Gabriel", "Gabriel Sardo") == 1.0
    assert similarity("Peter Kovač", "Kovac, Peter") == 1.0
    assert similarity("Woking FC", "Woking") == 1.0
    assert similarity("Fils A.", "Fils Arthur") > 0.9
    assert similarity("Shelton B.", "Ben Shelton") > 0.9
    assert similarity("Fils A.", "Fils Bernard") < 0.9
    assert similarity("Leeds United", "Leeds") >= 0.9
    assert similarity("Hamburger SV", "Hamburg") >= 0.9
    assert similarity("Borussia Monchengladbach", "Mönchengladbach") >= 0.9
    assert similarity("Manchester United", "Manchester City") < 0.8
    assert similarity("Boston Celtics", "Atlanta Hawks") < 0.6
    print("Všetky testy prešli ✅")


if __name__ == "__main__":
    run()
