"""Regresia: rozdiel dvoch pozorovaní nie je dvojnásobkom p95 jedného intervalu."""
from .cadence_audit import gaps, quantiles


def run():
    sequences = [[0, 10, 20, 50], [1, 11], [5]]
    assert gaps(sequences, 1) == [10, 10, 10, 30]
    assert gaps(sequences, 2) == [20, 40]  # nie 60; nemiešať časy dvoch zápasov
    assert quantiles(gaps(sequences, 2)) == [20, 40, 40, 40]
    assert quantiles(gaps([[1]], 1)) is None


if __name__ == '__main__':
    run()
