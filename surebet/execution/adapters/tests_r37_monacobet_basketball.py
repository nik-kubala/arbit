"""R37 reproducing tests for MonacoBetSK basketball OT winner, inline HC handicap, Q1-Q3 totals, and redacted miss diagnostics."""
from __future__ import annotations

from decimal import Decimal
import unittest

from ..journal import LiveExecutionForbiddenError
from . import tests_r34a2_monacobet as shell
from .monacobet import (
    _MONACOBET_DETAIL_URL_TEMPLATE,
    _PORTAL,
    _resolve_monaco_market_spec,
    _resolve_monaco_outcome,
)


def _hc_row(home_hcp: str, away_hcp: str, home_odd: str = '1.85', away_odd: str = '1.90', *, draw_odd: str | None = None) -> str:
    draw = (f'<ds-odd><button class="odd-btn">HC X <span class="odd-btn--odd">{draw_odd}</span></button></ds-odd>'
            if draw_odd is not None else '')
    return (
        '<div class="odds-row odds-row-special">'
        f'<ds-odd><button class="odd-btn">HC 1 {home_hcp} <span class="odd-btn--odd">{home_odd}</span></button></ds-odd>'
        f'{draw}'
        f'<ds-odd><button class="odd-btn">HC 2 {away_hcp} <span class="odd-btn--odd">{away_odd}</span></button></ds-odd>'
        '</div>'
    )


def _ou_row(line: str, under_odd: str = '1.88', over_odd: str = '1.90') -> str:
    return (
        '<div class="odds-row odds-row-special">'
        f'<ds-special-value-column style="display:contents"><span class="special-odd-btn">{line}</span></ds-special-value-column>'
        f'<ds-odd><button class="odd-btn">Menej <span class="odd-btn--odd">{under_odd}</span></button></ds-odd>'
        f'<ds-odd><button class="odd-btn">Viac <span class="odd-btn--odd">{over_odd}</span></button></ds-odd>'
        '</div>'
    )


def _simple_row(buttons: tuple[tuple[str, str], ...]) -> str:
    body = ''.join(
        f'<ds-odd><button class="odd-btn">{lbl} <span class="odd-btn--odd">{odd}</span></button></ds-odd>'
        for lbl, odd in buttons
    )
    return f'<div class="odds-row odds-row-special">{body}</div>'


def _ds_group(title: str, rows_html: str, *, expanded: bool = True) -> str:
    cls = 'match-special-bet-pick-group selected' if expanded else 'match-special-bet-pick-group'
    hidden = '' if expanded else ' hidden'
    return (
        '<ds-bet-group>'
        f'<div class="{cls}" onclick="this.classList.toggle(\'selected\');'
        'let s=this.nextElementSibling;while(s&&!s.classList.contains(\'match-special-bet-pick-group\'))'
        '{s.hidden=!s.hidden;s=s.nextElementSibling}">'
        f'<span class="match-special-bet-pick-group--label">{title}</span></div>'
        f'<div class="odds-row--wrapper"{hidden}>{rows_html}</div>'
        '</ds-bet-group>'
    )


def _quarter_grouped_ds_bet_group(subgroups: list[tuple[str, list[str], bool]]) -> str:
    """Model DualSoft groupBySpecifier='quarternr': one <ds-bet-group> with N subgroup headers + row wrappers."""
    parts = ['<ds-bet-group>']
    for title, row_list, expanded in subgroups:
        cls = 'match-special-bet-pick-group selected' if expanded else 'match-special-bet-pick-group'
        hidden = '' if expanded else ' hidden'
        parts.append(
            f'<div class="{cls}" onclick="this.classList.toggle(\'selected\');'
            'let s=this.nextElementSibling;while(s&&!s.classList.contains(\'match-special-bet-pick-group\'))'
            '{s.hidden=!s.hidden;s=s.nextElementSibling}">'
            f'<span class="match-special-bet-pick-group--label">{title}</span></div>'
        )
        for row_html in row_list:
            parts.append(f'<div class="odds-row--wrapper"{hidden}>{row_html}</div>')
    parts.append('</ds-bet-group>')
    return ''.join(parts)


class TestR37MonacoBetSpecResolution(unittest.TestCase):
    def test_146_handicap_ot_spec_and_outcome(self) -> None:
        spec = _resolve_monaco_market_spec('Handicap (incl. overtime)', '146:hcp=-9.5')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.family, 'handicap_ot')
        self.assertEqual(spec.line, Decimal('-9.5'))
        self.assertIn('handicap (vratane predlzenia)', spec.group_labels)
        self.assertEqual(
            _resolve_monaco_outcome('Handicap hostia $a vyhrá na základe handicapu', '50431', spec, 'BC Vienna', 'Nitra Blue Wings'),
            '2',
        )
        self.assertEqual(
            _resolve_monaco_outcome('Handicap domáci $h vyhrá na základe handicapu', '50430', spec, 'BC Vienna', 'Nitra Blue Wings'),
            '1',
        )
        # Canonical pts_ah_-9.5 with 146:hcp=-9.5 is accepted; conflicting sign or wrong betCode rejected.
        spec_can = _resolve_monaco_market_spec('pts_ah_-9.5', '146:hcp=-9.5')
        self.assertIsNotNone(spec_can)
        self.assertEqual(spec_can.family, 'handicap_ot')
        self.assertIsNone(_resolve_monaco_market_spec('pts_ah_+9.5', '146:hcp=-9.5'))
        self.assertIsNone(_resolve_monaco_market_spec('pts_ah_-9.5', '604:hcp=-9.5'))
        self.assertIsNone(_resolve_monaco_market_spec('pts_ah_-9.5', None))
        self.assertIsNone(_resolve_monaco_market_spec('Handicap (incl. overtime)', '146:quarternr=1,hcp=-9.5'))
        # Conflicting side or foreign selection_id rejected.
        self.assertIsNone(_resolve_monaco_outcome('Handicap domáci $h vyhrá na základe handicapu', '50431', spec, 'BC Vienna', 'Nitra Blue Wings'))
        self.assertIsNone(_resolve_monaco_outcome('Handicap hostia $a vyhrá na základe handicapu', '50430', spec, 'BC Vienna', 'Nitra Blue Wings'))
        self.assertIsNone(_resolve_monaco_outcome('HC 2 -9.5', '50431', spec, 'BC Vienna', 'Nitra Blue Wings'))
        self.assertIsNone(_resolve_monaco_outcome('Handicap hostia $a vyhrá na základe handicapu', '53878', spec, 'BC Vienna', 'Nitra Blue Wings'))

    def test_140_winner_ot_and_364_away_total_ot_labels(self) -> None:
        spec140 = _resolve_monaco_market_spec('Winner (incl. overtime)', '140:NULL')
        self.assertIsNotNone(spec140)
        self.assertEqual(spec140.family, 'winner_ot')
        self.assertIn('vysledok zapasu (vratane predlzenia)', spec140.group_labels)
        self.assertNotIn('vysledok zapasu', spec140.group_labels)
        self.assertEqual(_resolve_monaco_outcome('Hostia', '50293', spec140, 'BC Vienna', 'Nitra Blue Wings'), '2')
        # Regular-time 1x2 selection_ids or draw must never match 140.
        self.assertIsNone(_resolve_monaco_outcome('Remíza', '2', spec140, 'BC Vienna', 'Nitra Blue Wings'))
        self.assertIsNone(_resolve_monaco_outcome('Hostia', '3', spec140, 'BC Vienna', 'Nitra Blue Wings'))
        self.assertIsNone(_resolve_monaco_market_spec('1x2', '140:NULL'))
        self.assertIsNone(_resolve_monaco_market_spec('Winner (incl. overtime)', '558:NULL'))

        spec364 = _resolve_monaco_market_spec('Away total (incl. overtime)', '364:total=79.5')
        self.assertIsNotNone(spec364)
        self.assertIn('pocet bodov hosti v zapase (vratane predlzenia)', spec364.group_labels)
        self.assertNotIn('pocet bodov hosti v zapase', spec364.group_labels)

    def test_378_quarter_totals_q1_to_q3_strict_and_q4_rejected(self) -> None:
        for q, expected_lbl in (
            ('1', '1. stvrtina - pocet bodov'),
            ('2', '2. stvrtina - pocet bodov'),
            ('3', '3. stvrtina - pocet bodov'),
        ):
            with self.subTest(quarter=q):
                spec = _resolve_monaco_market_spec('{!quarternr} quarter - total', f'378:quarternr={q},total=55.5')
                self.assertIsNotNone(spec)
                self.assertEqual(spec.family, f'q{q}_total')
                self.assertEqual(spec.line, Decimal('55.5'))
                self.assertIn(expected_lbl, spec.group_labels)
                self.assertEqual(
                    _resolve_monaco_outcome('{!quarternr} quarter - total_+ {total}', '201175', spec, 'Boston Celtics', 'Portland Trail Blazers'),
                    'Viac',
                )
                self.assertEqual(
                    _resolve_monaco_outcome('{!quarternr} quarter - total_- {total}', '201176', spec, 'Boston Celtics', 'Portland Trail Blazers'),
                    'Menej',
                )
                spec_can = _resolve_monaco_market_spec(f'q{q}_pts_totals_55.5', f'378:quarternr={q},total=55.5')
                self.assertEqual(spec_can, spec)

        # Q4 MUST stay rejected (OT ambiguity); wrong quarter/line/team/id/selection MUST fail closed.
        for market, mid in (
            ('{!quarternr} quarter - total', '378:quarternr=4,total=55.5'),
            ('q4_pts_totals_55.5', '378:quarternr=4,total=55.5'),
            ('q2_pts_totals_55.5', '378:quarternr=1,total=55.5'),
            ('q1_pts_totals_56.5', '378:quarternr=1,total=55.5'),
            ('{!quarternr} quarter - total', '378:total=55.5'),
            ('{!quarternr} quarter - total', '378:quarternr=1,total=55.5,extra=1'),
            ('{!quarternr} quarter - total', None),
            ('{!quarternr} quarter - Home total', '378:quarternr=1,total=55.5'),
            ('1st half - total', '378:quarternr=1,total=55.5'),
            ('Total (incl. overtime)', '378:quarternr=1,total=55.5'),
        ):
            with self.subTest(reject=(market, mid)):
                self.assertIsNone(_resolve_monaco_market_spec(market, mid))

        spec_q1 = _resolve_monaco_market_spec('{!quarternr} quarter - total', '378:quarternr=1,total=55.5')
        assert spec_q1 is not None
        for sel, sid in (
            ('{!quarternr} quarter - total_- {total}', '201175'),
            ('{!quarternr} quarter - total_+ {total}', '201176'),
            ('{!quarternr} quarter - Home total_+ {total}', '201175'),
            ('Viac', '50445'),
            ('2. štvrtina Viac', '201175'),
            ('Viac 56.5', '201175'),
        ):
            with self.subTest(bad_outcome=(sel, sid)):
                self.assertIsNone(_resolve_monaco_outcome(sel, sid, spec_q1, 'Boston Celtics', 'Portland Trail Blazers'))


class TestR37MonacoBetBasketballChromium(shell.TestH2H):
    """End-to-end offline Chromium DOM + CDP prepare_leg reproducing all post-13:32 MonacoBetSK failures."""

    def _mount_basketball(self, groups_html: str, *, home: str = 'BC Vienna', away: str = 'Nitra Blue Wings') -> None:
        self.page.set_content(
            '<style>ds-match-special-header,ds-bet-group {display:block}</style>'
            '<span class="ticket-header--matches-nmb">0</span><div class="empty-ticket--wrapper">Empty</div>'
            '<ds-ticket><div class="ticket-wrapper">Ticket</div></ds-ticket>'
            f'<ds-match-special><ds-match-special-header><span class="home">{home}</span>'
            f' vs <span class="away">{away}</span></ds-match-special-header>'
            f'{groups_html}</ds-match-special>'
        )
        # Model exact DualSoft betslip rendering (useBetPickGroupNameInTicket=true):
        # - svPos=L (has .special-odd-btn): "<group> • <tip> <line> <odd>"
        # - svPos=I / H (no .special-odd-btn, e.g. HC 1 -9.5 / HC 2 +9.5 or 1 / 2): "<group> • <tip> <odd>"
        self.page.evaluate('''([home, away]) => {
          for (const b of document.querySelectorAll('button.odd-btn')) b.onclick = () => {
            const row = b.closest('.odds-row');
            const wrapper = row.closest('.odds-row--wrapper');
            let hdr = wrapper ? wrapper.previousElementSibling : null;
            while (hdr && !hdr.classList.contains('match-special-bet-pick-group')) hdr = hdr.previousElementSibling;
            const group = (hdr || b.closest('ds-bet-group')).querySelector('.match-special-bet-pick-group--label').innerText.trim();
            const sv = row.querySelector('.special-odd-btn');
            const price = b.querySelector('.odd-btn--odd').innerText.trim();
            const tip = b.firstChild.textContent.trim();
            const tipLine = sv ? `${group}\\n•\\n${tip}\\n${sv.innerText.trim()}\\n${price}` : `${group}\\n•\\n${tip}\\n${price}`;
            document.querySelector('.ticket-header--matches-nmb').innerText = '1';
            document.querySelector('.empty-ticket--wrapper').hidden = true;
            document.querySelector('.ticket-wrapper').innerHTML = `<ds-ticket-match id="123-ticket"><div class="ticket-match--wrapper">
              <span class="ticket-match-teams--team">${home}</span><span class="ticket-match-teams--team away">${away}</span>
              <div class="ticket-match-tip">${tipLine}</div>
              <div class="ticket-match-close-btn">Remove</div></div></ds-ticket-match>
              <input class="ticket-payin-input-field" type="number" id="change">
              <div class="ticket-details-max-win">0.00 €</div><button class="ticket-payin-btn" type="button">Blocked</button>`;
            document.querySelector('.ticket-payin-btn').onclick = () => document.body.dataset.forbidden = 'yes';
            document.querySelector('.ticket-match-close-btn').onclick = () => {
              document.querySelector('.ticket-header--matches-nmb').innerText = '0';
              document.querySelector('.ticket-wrapper').innerText = 'Ticket';
              document.querySelector('.empty-ticket--wrapper').hidden = false;
            };
            document.querySelector('#change').onblur = e => {
              document.querySelector('.ticket-details-max-win').innerText = (+e.target.value * Number(price)).toFixed(2) + ' €';
            };
          };
        }''', [home, away])

    def _fresh_adapter(self):
        ad = shell.MonacoBetDryRunAdapter(self.driver, audit=self.audit, minimal_prep_screenshots=True)
        ad._safe_screenshot = lambda: None
        return ad

    def test_146_handicap_ot_inline_away_and_home_and_negative_sign_safety(self) -> None:
        html = (
            _ds_group('Výsledok zápasu', _simple_row((('1', '1.30'), ('X', '15.0'), ('2', '3.50'))))
            + _ds_group('Handicap bodov v zápase ', _hc_row('-9.5', '+9.5', '1.80', '1.80', draw_odd='14.0'))
            + _ds_group(
                'Handicap (vrátane predĺženia)',
                _hc_row('-8.5', '+8.5', '1.75', '2.05')
                + _hc_row('-9.5', '+9.5', '1.85', '1.90')
                + _hc_row('+9.5', '-9.5', '1.12', '5.50')
                + _hc_row('-10.5', '+10.5', '1.98', '1.78'),
                expanded=True,
            )
            + _ds_group('Handicap bodov v zápase (vrátane predĺženia) ', _hc_row('-9.5', '+9.5', '1.81', '1.81', draw_odd='13.5'))
        )
        self._mount_basketball(html)
        # Exact prod payload for 7x 146 failures: market_id="146:hcp=-9.5", selection_id="50431" (away -> HC 2 +9.5).
        ad = self._fresh_adapter()
        res = ad.prepare_leg(
            _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
            1, Decimal('1.90'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=-9.5', selection_id='50431',
        )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(res.observed_odds, Decimal('1.90'))
        self.assertEqual(res.potential_payout_cents, 190)
        self.assertIn('HC 2 +9.5', self.page.locator('.ticket-match-tip').inner_text())
        self.assertIsNone(self.page.locator('body').get_attribute('data-forbidden'))

        # Verify betslip rejects opposite sign (HC 2 -9.5), wrong side (HC 1 -9.5), and RT / 3-way group!
        leg, = ad._betslip_leg_elements()
        for bad_tip in (
            'Handicap (vrátane predĺženia)\n•\nHC 2 -9.5\n1.90',
            'Handicap (vrátane predĺženia)\n•\nHC 1 -9.5\n1.90',
            'Handicap (vrátane predĺženia)\n•\nHC 1 +9.5\n1.90',
            'Handicap\n•\nHC 2 +9.5\n1.90',
            'Handicap bodov v zápase\n•\nHC 2 +9.5\n1.90',
            'Handicap bodov v zápase (vrátane predĺženia)\n•\nHC 2 +9.5\n1.90',
        ):
            with self.subTest(bad_tip=bad_tip):
                self.page.locator('.ticket-match-tip').evaluate('(e,t) => e.innerText=t', bad_tip)
                self.assertTrue(ad._read_betslip_leg_info(leg)['suspended'])
        # Restore valid slip and confirm clean clear_betslip.
        self.page.locator('.ticket-match-tip').evaluate(
            'e => e.innerText="Handicap (vrátane predĺženia)\\n•\\nHC 2 +9.5\\n1.90"'
        )
        self.assertTrue(ad.clear_betslip())

        # Positive home handicap 146:hcp=9.5 + away 50431 -> MUST select HC 2 -9.5 @ 5.50 (NOT HC 2 +9.5)!
        ad2 = self._fresh_adapter()
        res2 = ad2.prepare_leg(
            _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
            1, Decimal('5.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=9.5', selection_id='50431',
        )
        self.assertTrue(res2.ready, res2.reason)
        self.assertEqual(res2.observed_odds, Decimal('5.50'))
        self.assertIn('HC 2 -9.5', self.page.locator('.ticket-match-tip').inner_text())
        self.assertTrue(ad2.clear_betslip())

        # Home side 146:hcp=-9.5 + 50430 -> MUST select HC 1 -9.5 @ 1.85!
        ad3 = self._fresh_adapter()
        res3 = ad3.prepare_leg(
            _PORTAL, 'pts_ah_-9.5', 'Handicap domáci $h vyhrá na základe handicapu',
            1, Decimal('1.85'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=-9.5', selection_id='50430',
        )
        self.assertTrue(res3.ready, res3.reason)
        self.assertEqual(res3.observed_odds, Decimal('1.85'))
        self.assertIn('HC 1 -9.5', self.page.locator('.ticket-match-tip').inner_text())
        self.assertTrue(ad3.clear_betslip())

    def test_hidden_quarter_heading_still_bounds_rows(self) -> None:
        groups = _quarter_grouped_ds_bet_group([
            ('1. štvrtina - počet bodov', [_ou_row('54.5')], True),
            ('2. štvrtina - počet bodov', [_ou_row('55.5')], True),
        ])
        self._mount_basketball(groups, home='Boston Celtics', away='Portland Trail Blazers')
        self.page.locator('.match-special-bet-pick-group').nth(1).evaluate('e => e.style.display="none"')
        ad = self._fresh_adapter()
        self.client.calls.clear()
        res = ad.prepare_leg(
            _PORTAL, 'q1_pts_totals_55.5', '{!quarternr} quarter - total_+ {total}', 1, Decimal('1.50'),
            fixture='123', event_name='Boston Celtics - Portland Trail Blazers',
            market_id='378:quarternr=1,total=55.5', selection_id='201175',
        )
        self.assertFalse(res.ready)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_inline_handicap_requires_two_readable_opposing_sides(self) -> None:
        for row in (_hc_row('-9.5', '+9.5', draw_odd=''),
                    _simple_row((('HC 2 +9.5', '1.90'),)),
                    _hc_row('-9.5', '+9.5', home_odd='--')):
            with self.subTest(row=row):
                self._mount_basketball(_ds_group('Handicap (vrátane predĺženia)', row))
                ad = self._fresh_adapter()
                self.client.calls.clear()
                res = ad.prepare_leg(
                    _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
                    1, Decimal('1.50'), fixture='123', event_name='BC Vienna - Nitra Blue Wings',
                    market_id='146:hcp=-9.5', selection_id='50431',
                )
                self.assertFalse(res.ready)
                self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_146_rejects_opposite_sign_only_3way_row_bare_button_and_duplicates(self) -> None:
        # Only opposite sign +9.5 (HC 1 +9.5 / HC 2 -9.5) offered when -9.5 requested -> market_not_found!
        self._mount_basketball(_ds_group('Handicap (vrátane predĺženia)', _hc_row('+9.5', '-9.5', '1.12', '5.50')))
        ad = self._fresh_adapter()
        self.client.calls.clear()
        res = ad.prepare_leg(
            _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
            1, Decimal('1.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=-9.5', selection_id='50431',
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.reason, 'market_not_found')
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)
        miss_meta = ad._selection_not_found_meta()
        self.assertEqual(miss_meta['detail_miss_stage'], 'line_missing')
        self.assertEqual(miss_meta['detail_group_count'], 1)

        # Bare "2" button with NO ds-special-value-column must NEVER match a line handicap!
        self._mount_basketball(_ds_group('Handicap (vrátane predĺženia)', _simple_row((('1', '1.85'), ('2', '1.90')))))
        ad_bare = self._fresh_adapter()
        self.assertFalse(ad_bare.prepare_leg(
            _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
            1, Decimal('1.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=-9.5', selection_id='50431',
        ).ready)

        # 3-way row with HC X inside 2-way handicap group must be rejected!
        self._mount_basketball(_ds_group('Handicap (vrátane predĺženia)', _hc_row('-9.5', '+9.5', '1.85', '1.90', draw_odd='14.0')))
        ad_3w = self._fresh_adapter()
        self.assertFalse(ad_3w.prepare_leg(
            _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
            1, Decimal('1.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=-9.5', selection_id='50431',
        ).ready)

        # Duplicate matching rows -> ambiguous -> rejected!
        self._mount_basketball(_ds_group('Handicap (vrátane predĺženia)', _hc_row('-9.5', '+9.5') + _hc_row('-9.5', '+9.5')))
        ad_dup = self._fresh_adapter()
        self.assertFalse(ad_dup.prepare_leg(
            _PORTAL, 'Handicap (incl. overtime)', 'Handicap hostia $a vyhrá na základe handicapu',
            1, Decimal('1.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='146:hcp=-9.5', selection_id='50431',
        ).ready)

    def test_140_winner_ot_vs_regular_time_1x2_strict_isolation(self) -> None:
        # Both 1x2 ('Výsledok zápasu') AND OT winner ('Výsledok zápasu (vrátane predĺženia)') present.
        html = (
            _ds_group('Výsledok zápasu', _simple_row((('1', '1.50'), ('X', '14.0'), ('2', '2.90'))))
            + _ds_group('Výsledok zápasu (vrátane predĺženia)', _simple_row((('1', '1.42'), ('2', '2.35'))))
        )
        self._mount_basketball(html)
        ad = self._fresh_adapter()
        res = ad.prepare_leg(
            _PORTAL, 'Winner (incl. overtime)', 'Hostia',
            1, Decimal('2.35'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='140:NULL', selection_id='50293',
        )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(res.observed_odds, Decimal('2.35'))
        self.assertIn('Výsledok zápasu (vrátane predĺženia)', self.page.locator('.ticket-match-tip').inner_text())

        # Betslip showing regular-time 'Výsledok zápasu' MUST be rejected for 140!
        leg, = ad._betslip_leg_elements()
        self.page.locator('.ticket-match-tip').evaluate('e => e.innerText="Výsledok zápasu\\n•\\n2\\n2.35"')
        self.assertTrue(ad._read_betslip_leg_info(leg)['suspended'])

        # If ONLY regular-time 'Výsledok zápasu' exists in DOM, 140 MUST fail closed with market_not_found!
        self._mount_basketball(_ds_group('Výsledok zápasu', _simple_row((('1', '1.50'), ('X', '14.0'), ('2', '2.90')))))
        ad_rt = self._fresh_adapter()
        self.client.calls.clear()
        res_rt = ad_rt.prepare_leg(
            _PORTAL, 'Winner (incl. overtime)', 'Hostia',
            1, Decimal('1.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='140:NULL', selection_id='50293',
        )
        self.assertFalse(res_rt.ready)
        self.assertEqual(res_rt.reason, 'market_not_found')
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_364_away_total_ot_exact_slovak_heading_and_rt_rejection(self) -> None:
        html = (
            _ds_group('Počet bodov hostí v zápase', _ou_row('79.5', '1.80', '1.80'), expanded=False)
            + _ds_group('Počet bodov domácich v zápase (vrátane predĺženia)', _ou_row('79.5', '1.82', '1.82'), expanded=False)
            + _ds_group('Počet bodov hostí v zápase (vrátane predĺženia)', _ou_row('79.5', '1.92', '1.84'), expanded=False)
        )
        self._mount_basketball(html)
        ad = self._fresh_adapter()
        res = ad.prepare_leg(
            _PORTAL, 'Away total (incl. overtime)', 'Menej Hostia dajú menej bodov ako ponúknutý limit s predĺžením',
            1, Decimal('1.92'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='364:total=79.5', selection_id='50478',
        )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(res.observed_odds, Decimal('1.92'))
        self.assertEqual(self.page.locator('.match-special-bet-pick-group.selected').count(), 1)

    def test_378_quarter_total_multi_subgroup_isolation_and_negative_guards(self) -> None:
        # Exact DualSoft single <ds-bet-group> with 4 quarter subgroups (all collapsed, all having 55.5!).
        q_group = _quarter_grouped_ds_bet_group([
            ('1. štvrtina - počet bodov', [_ou_row('54.5', '1.75', '2.05'), _ou_row('55.5', '1.88', '1.92')], False),
            ('2. štvrtina - počet bodov', [_ou_row('55.5', '1.85', '1.95')], False),
            ('3. štvrtina - počet bodov', [_ou_row('55.5', '1.83', '1.97')], False),
            ('4. štvrtina - počet bodov', [_ou_row('55.5', '1.80', '2.00')], False),
        ])
        home_q_group = _quarter_grouped_ds_bet_group([
            ('1. štvrtina - Domáci počet bodov', [_ou_row('55.5', '1.70', '2.10')], True),
        ])
        self._mount_basketball(home_q_group + q_group, home='Boston Celtics', away='Portland Trail Blazers')

        # Exact prod #02 payload: 378:quarternr=1,total=55.5, selection_id="201175" (Over -> Viac @ 1.92).
        ad = self._fresh_adapter()
        res = ad.prepare_leg(
            _PORTAL, '{!quarternr} quarter - total', '{!quarternr} quarter - total_+ {total}',
            1, Decimal('1.92'),
            fixture='123', event_name='Boston Celtics - Portland Trail Blazers',
            market_id='378:quarternr=1,total=55.5', selection_id='201175',
        )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(res.observed_odds, Decimal('1.92'))
        self.assertIn('1. štvrtina - počet bodov', self.page.locator('.ticket-match-tip').inner_text())
        # Only Q1 header expanded inside q_group; Q2/Q3/Q4 stay collapsed!
        self.assertEqual(self.page.locator('ds-bet-group').nth(1).locator('.match-special-bet-pick-group.selected').count(), 1)
        # Wrong quarter on slip MUST fail verification.
        leg, = ad._betslip_leg_elements()
        self.page.locator('.ticket-match-tip').evaluate('e => e.innerText="2. štvrtina - počet bodov\\n•\\nViac\\n55.5\\n1.92"')
        self.assertTrue(ad._read_betslip_leg_info(leg)['suspended'])
        self.page.locator('.ticket-match-tip').evaluate('e => e.innerText="1. štvrtina - počet bodov\\n•\\nViac\\n55.5\\n1.92"')
        self.assertTrue(ad.clear_betslip())

        # Q2 works and selects Q2's exact odd 1.95 (NOT Q1's 1.92!).
        ad2 = self._fresh_adapter()
        res2 = ad2.prepare_leg(
            _PORTAL, 'q2_pts_totals_55.5', '{!quarternr} quarter - total_+ {total}',
            1, Decimal('1.95'),
            fixture='123', event_name='Boston Celtics - Portland Trail Blazers',
            market_id='378:quarternr=2,total=55.5', selection_id='201175',
        )
        self.assertTrue(res2.ready, res2.reason)
        self.assertEqual(res2.observed_odds, Decimal('1.95'))
        self.assertIn('2. štvrtina - počet bodov', self.page.locator('.ticket-match-tip').inner_text())
        self.assertTrue(ad2.clear_betslip())

        # Q4 MUST be rejected before clicking anything!
        ad_q4 = self._fresh_adapter()
        self.client.calls.clear()
        res_q4 = ad_q4.prepare_leg(
            _PORTAL, '{!quarternr} quarter - total', '{!quarternr} quarter - total_+ {total}',
            1, Decimal('1.50'),
            fixture='123', event_name='Boston Celtics - Portland Trail Blazers',
            market_id='378:quarternr=4,total=55.5', selection_id='201175',
        )
        self.assertFalse(res_q4.ready)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

        # Duplicate Q1 header inside <ds-bet-group> -> ambiguity rejected!
        dup_q = _quarter_grouped_ds_bet_group([
            ('1. štvrtina - počet bodov', [_ou_row('55.5', '1.88', '1.92')], True),
            ('1. štvrtina - počet bodov', [_ou_row('55.5', '1.88', '1.92')], True),
        ])
        self._mount_basketball(dup_q, home='Boston Celtics', away='Portland Trail Blazers')
        ad_dup = self._fresh_adapter()
        self.assertFalse(ad_dup.prepare_leg(
            _PORTAL, '{!quarternr} quarter - total', '{!quarternr} quarter - total_+ {total}',
            1, Decimal('1.50'),
            fixture='123', event_name='Boston Celtics - Portland Trail Blazers',
            market_id='378:quarternr=1,total=55.5', selection_id='201175',
        ).ready)

    def test_market_not_found_diagnostics_bounded_and_strictly_redacted(self) -> None:
        groups = (
            _ds_group('Výsledok zápasu 123.45 EUR', _simple_row((('1', '1.50'), ('2', '2.50'))))
            + _ds_group('Tajná € 99.99 user@example.com ' + 'x' * 80, _simple_row((('1', '1.50'), ('2', '2.50'))))
            + ''.join(_ds_group(f'Extra skupina {i}', _simple_row((('1', '1.50'), ('2', '2.50')))) for i in range(20))
        )
        self._mount_basketball(groups)
        ad = self._fresh_adapter()
        res = ad.prepare_leg(
            _PORTAL, 'Winner (incl. overtime)', 'Hostia',
            1, Decimal('1.50'),
            fixture='123', event_name='BC Vienna - Nitra Blue Wings',
            market_id='140:NULL', selection_id='50293',
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.reason, 'market_not_found')
        meta = ad._selection_not_found_meta()
        self.assertEqual(meta['miss'], 'market_not_found')
        self.assertEqual(meta['detail_miss_stage'], 'group_missing')
        self.assertEqual(meta['detail_group_count'], 22)
        self.assertNotIn('detail_group_headings', meta)
        self.assertNotIn('Tajná', repr(meta))
        # Safety invariant: submit/cancel remain forbidden.
        for fn in (ad.submit_leg, ad.cancel_leg_online):
            with self.assertRaises(LiveExecutionForbiddenError):
                fn(None)

    def test_collapsed_inline_handicap_expands_and_tennis_game_set_handicaps_work(self) -> None:
        html = (
            _ds_group('Handicap gemov v zápase', _hc_row('-3.5', '+3.5', '1.88', '1.92'), expanded=False)
            + _ds_group('Handicap setov v zápase', _hc_row('-1.5', '+1.5', '2.15', '1.68'), expanded=False)
        )
        self._mount_basketball(html, home='Player A', away='Player B')
        ad = self._fresh_adapter()
        res = ad.prepare_leg(
            _PORTAL, 'Game handicap', '$a gem handicap',
            1, Decimal('1.92'),
            fixture='123', event_name='Player A - Player B',
            market_id='985:hcp=-3.5', selection_id='253',
        )
        self.assertTrue(res.ready, res.reason)
        self.assertIn('HC 2 +3.5', self.page.locator('.ticket-match-tip').inner_text())
        self.assertTrue(ad.clear_betslip())

        ad2 = self._fresh_adapter()
        res2 = ad2.prepare_leg(
            _PORTAL, 'Set handicap', '$h vyhráva zápas s handicapom',
            1, Decimal('2.15'),
            fixture='123', event_name='Player A - Player B',
            market_id='987:hcp=-1.5', selection_id='50538',
        )
        self.assertTrue(res2.ready, res2.reason)
        self.assertIn('HC 1 -1.5', self.page.locator('.ticket-match-tip').inner_text())
        self.assertTrue(ad2.clear_betslip())


for _name in [n for n in dir(shell.TestH2H) if n.startswith('test_')]:
    setattr(TestR37MonacoBetBasketballChromium, _name, None)


if __name__ == '__main__':
    unittest.main()
