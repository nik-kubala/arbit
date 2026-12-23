"""R37: TipsportSK betslip renders the BTTS box threshold after the table name.

2026-12-23 14:18-15:29, 12/12 TipsportSK attempts (Fajr Sepasi - Shams Azar, fixture 8810162,
market 2315521899, selection 2816462333, "Nie" 1.72) failed with betslip_leg_unverified: the
collector's market name is the table name "Každý tím dá v zápase" (mapping._DETAIL_BTTS), while
the slip row reads "Každý tím dá v zápase 1 a viac gólov: Nie". Only that exact box (the only one
mapping classifies as BTTS) may be accepted; any other threshold, period, choice, event or key is
rejected. Synthetic documents only, no outbound requests or screenshots.
"""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .tests_r26f_live_dom import _FakeEl
from .tests_r33_tt import ARGS, OfflineCase, SPORT_HTML, URL
from .tipsport import TIPSPORT_ACTIVE_SELECTORS, TipsportDryRunAdapter

EVENT = 'Fajr Sepasi - Shams Azar'
FIXTURE, MARKET_ID, SELECTION_ID = '8810162', '2315521899', '2816462333'
TABLE = 'Každý tím dá v zápase'
KEY = f'{SELECTION_ID}||{MARKET_ID}||1.72||{FIXTURE}'
OWN_ROW = f'oppRow||{KEY}'
OBSERVED_LABEL = 'Každý tím dá v zápase 1 a viac gólov: Nie'


def _adapter(market=TABLE, selection='Nie'):
    adapter = TipsportDryRunAdapter.__new__(TipsportDryRunAdapter)
    adapter._selectors = TIPSPORT_ACTIVE_SELECTORS
    adapter._driver = SimpleNamespace(wait_ms=lambda ms: None)
    adapter._event_id = FIXTURE
    adapter._pick = (KEY, EVENT, market, selection, '1.72')
    return adapter


def _read(adapter, label, *, event=EVENT, price='1.72', atid=OWN_ROW):
    row = _FakeEl(f'{event}\n{label}\n{price}', attrs={'data-atid': atid})
    with patch.object(TipsportDryRunAdapter, '_on_event', return_value=True):
        return adapter._read_betslip_leg_info(row)


def _verified(adapter, info):
    return (not info['suspended'] and info['live_odds'] is not None
            and adapter._is_requested_leg(info)
            and adapter._verify_betslip_leg_matches(info, selection='Nie', selection_id=SELECTION_ID))


class TipsportBttsBoxLabelTests(unittest.TestCase):
    def test_observed_production_row_is_verified(self):
        adapter = _adapter()
        info = _read(adapter, OBSERVED_LABEL)
        self.assertTrue(_verified(adapter, info), info)
        self.assertEqual(str(info['live_odds']), '1.72')
        self.assertEqual(info['selection_id'], SELECTION_ID)
        self.assertEqual(info['slip_key'], [SELECTION_ID, MARKET_ID, FIXTURE])

    def test_ano_box_row_is_verified_for_ano(self):
        adapter = _adapter(selection='Áno')
        info = _read(adapter, 'Každý tím dá v zápase 1 a viac gólov: Áno')
        self.assertFalse(info['suspended'], info)
        self.assertTrue(adapter._verify_betslip_leg_matches(info, selection='Áno', selection_id=SELECTION_ID))

    def test_wrong_threshold_period_choice_or_missing_box_rejected(self):
        for label in ('Každý tím dá v zápase 2 a viac gólov: Nie',
                      'Každý tím dá v zápase 3 a viac gólov: Nie',
                      'Každý tím dá v 1. polčase 1 a viac gólov: Nie',
                      'Každý tím dá v 2. polčase 1 a viac gólov: Nie',
                      'Každý tím dá v zápase 1 a viac gólov: Áno',
                      'Každý tím dá v zápase 1 a viac gólov',
                      'Každý tím dá v zápase 1 a viac gólov: Nie Áno',
                      'Každý tím dá v zápase 11 a viac gólov: Nie',
                      'Každý tím dá v zápase 1 a viac gólov v predĺžení: Nie',
                      'Každý tím dá v zápase: Nie',
                      'Počet gólov tímu v zápase 1 a viac gólov: Nie'):
            with self.subTest(label=label):
                adapter = _adapter()
                info = _read(adapter, label)
                self.assertTrue(info['suspended'], info)
                self.assertIsNone(info['live_odds'])
                self.assertFalse(_verified(adapter, info))

    def test_wrong_event_rejected(self):
        for event in ('Shams Azar - Fajr Sepasi', 'Fajr Sepasi - Other', 'Fajr Sepasi'):
            with self.subTest(event=event):
                adapter = _adapter()
                info = _read(adapter, OBSERVED_LABEL, event=event)
                self.assertTrue(info['suspended'], info)
                self.assertFalse(_verified(adapter, info))

    def test_wrong_row_key_rejected(self):
        for atid in (f'oppRow||2816462334||{MARKET_ID}||1.72||{FIXTURE}',
                     f'oppRow||{SELECTION_ID}||2315521898||1.72||{FIXTURE}',
                     f'oppRow||{SELECTION_ID}||{MARKET_ID}||1.72||8810163',
                     f'oppRow||{SELECTION_ID}||{MARKET_ID}||1.72',
                     f'content||ODD||{KEY}', ''):
            with self.subTest(atid=atid):
                adapter = _adapter()
                info = _read(adapter, OBSERVED_LABEL, atid=atid)
                self.assertTrue(info['suspended'], info)
                self.assertFalse(info['own_row'])
                self.assertFalse(_verified(adapter, info))

    def test_price_text_must_match_row_key(self):
        adapter = _adapter()
        info = _read(adapter, OBSERVED_LABEL, price='1.75')
        self.assertTrue(info['suspended'], info)
        self.assertFalse(_verified(adapter, info))

    def test_wrong_requested_selection_rejected(self):
        adapter = _adapter()
        info = _read(adapter, OBSERVED_LABEL)
        self.assertFalse(adapter._verify_betslip_leg_matches(info, selection='Áno', selection_id=SELECTION_ID))
        self.assertFalse(adapter._verify_betslip_leg_matches(info, selection='Nie', selection_id='2816462334'))

    def test_box_alias_not_applied_to_unproven_tables(self):
        # Half-time BTTS and team totals render formats are not yet evidenced: exact label only.
        for market, label in (('Každý tím dá v 1. polčase', 'Každý tím dá v 1. polčase 1 a viac gólov: Nie'),
                              ('Každý tím dá v 2. polčase', 'Každý tím dá v 2. polčase 1 a viac gólov: Nie'),
                              ('Počet gólov tímu v zápase', 'Počet gólov tímu v zápase 1 a viac gólov: Nie')):
            with self.subTest(market=market):
                adapter = _adapter(market=market)
                info = _read(adapter, label)
                self.assertTrue(info['suspended'], info)
                info = _read(adapter, f'{market}: Nie')
                self.assertFalse(info['suspended'], info)

    def test_existing_exact_and_vysledok_labels_unchanged(self):
        for market, label, ok in (('Výsledok', 'Výsledok: Nie', True), ('Výsledok', 'Výsledok zápasu: Nie', True),
                                  ('Výsledok zápasu', 'Výsledok: Nie', False),
                                  ('Počet gólov v zápase', 'Počet gólov v zápase: Nie', True)):
            with self.subTest(market=market, label=label):
                info = _read(_adapter(market=market), label)
                self.assertIs(info['suspended'], not ok, info)


BTTS_HTML = (SPORT_HTML.replace('ODD||789||456||2.10||123', 'ODD||789||456||1.72||123')
             .replace('oppRow||789||456||2.10||123', 'oppRow||789||456||1.72||123')
             .replace('>Alpha<br>2.10</button>', '>Nie<br>1.72</button>')
             .replace(f'Alpha - Beta<br>{ARGS["market"]}: Alpha<br>2.10</div>',
                      'Alpha - Beta<br>BOX: Nie<br>1.72</div>')
             .replace('10.50 EUR', '8.60 EUR'))
BTTS_ARGS = dict(ARGS, market=TABLE, selection='Nie', min_acceptable_odds='1.70')


class TipsportBttsBoxPrepareTests(OfflineCase):
    """Full dry-run preparation over real DOM/CDP, slip row rendered like production."""

    def prepare(self, box):
        self.docs[URL] = BTTS_HTML.replace('BOX', box)
        return self.adapter(URL).prepare_leg(URL, **BTTS_ARGS)

    def test_fixture_is_consistent(self):
        self.assertNotIn('2.10', BTTS_HTML)
        self.assertIn('Alpha - Beta<br>BOX: Nie<br>1.72</div>', BTTS_HTML)

    def test_production_slip_row_prepares(self):
        leg = self.prepare('Každý tím dá v zápase 1 a viac gólov')
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(self.page.locator('input').input_value(), '5')
        self.assertEqual(self.page.evaluate('[picks, submits]'), [1, 0])

    def test_other_boxes_never_prepare(self):
        for box in ('Každý tím dá v zápase 2 a viac gólov', 'Každý tím dá v 1. polčase 1 a viac gólov',
                    'Každý tím dá v zápase'):
            with self.subTest(box=box):
                leg = self.prepare(box)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.locator('input').input_value(), '')
                self.assertEqual(self.page.evaluate('[picks, submits]'), [1, 0])


if __name__ == '__main__':
    unittest.main()
