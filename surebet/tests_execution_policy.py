import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .owner_stake import total_stake
from .execution_policy import (
    BOOKMAKER_STORNO,
    DEFAULTS,
    LEGACY_DEFAULTS,
    PRESETS,
    apply_preset,
    canonical_pair,
    evaluate_latency_cutoff,
    evaluate_pair_risk,
    is_double_no_online_storno,
    normalize_pair,
    policy,
    presets_payload,
    validate,
)


class ExecutionTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=d + '/stake'):
            path = Path(d) / 'stake'
            path.write_text('{"total_stake":50}')
            self.assertEqual(policy()['stake'], 50)
            rule = policy()
            rule.pop('stake')
            rule.update(start='22:00', end='05:00', spacing=45, leg_limit=0, daily_cap=70, two_only=False)
            total_stake(25, execution=validate(rule))
            self.assertEqual(total_stake(), 25)
            self.assertEqual(policy(), dict(rule, stake=25))
            total_stake(31)
            self.assertEqual(policy(), dict(rule, stake=31))
            path.write_text('{')
            with self.assertRaises(ValueError):
                total_stake(27)
            total_stake(25, execution=validate(rule))
            self.assertEqual(policy(), dict(rule, stake=25))
            with self.assertRaises(ValueError):
                total_stake(execution=rule)
            for k, v in [('daily_limit', True), ('leg_limit', float('nan')), ('spacing', -1),
                         ('start', '24:00'), ('start', rule['end']), ('two_only', 1), ('other', 1)]:
                with self.assertRaises(ValueError):
                    validate({**rule, k: v})

    def test_legacy_7_key_backwards_compatibility_no_silent_overwrite(self):
        legacy_rules = dict(
            leg_limit=15, daily_limit=4, daily_cap=0,
            start='08:00', end='22:00', spacing=0, two_only=True,
        )
        raw_payload = json.dumps({'total_stake': 25, 'execution': legacy_rules})
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=d + '/stake'):
            path = Path(d) / 'stake'
            path.write_text(raw_payload, encoding='utf-8')
            loaded = policy()
            self.assertEqual(loaded['stake'], 25)
            for k, v in legacy_rules.items():
                self.assertEqual(loaded[k], v)
            self.assertEqual(loaded['double_no_storno_action'], 'warn')
            self.assertEqual(loaded['blocked_pairs'], [])
            self.assertEqual(loaded['pair_risk_overrides'], {})
            self.assertEqual(loaded['latency_warn_soft_sec'], 10.0)
            self.assertEqual(loaded['latency_warn_hard_sec'], 15.0)
            # Reading legacy policy must never overwrite the owner file or alter 25 EUR stake.
            self.assertEqual(path.read_text(encoding='utf-8'), raw_payload)
            self.assertEqual(total_stake(), 25.0)

            # validate() accepts legacy 7-key dicts without mutating input.
            snapshot = copy.deepcopy(legacy_rules)
            validated = validate(legacy_rules)
            self.assertEqual(legacy_rules, snapshot)
            self.assertEqual(validated['double_no_storno_action'], 'warn')
            self.assertEqual(validated['latency_warn_soft_sec'], 10.0)
            self.assertEqual(validated['latency_warn_hard_sec'], 15.0)

            # Fail-closed on explicit null execution or missing required legacy key.
            path.write_text(json.dumps({'total_stake': 25, 'execution': None}), encoding='utf-8')
            with self.assertRaises(ValueError):
                policy()
            incomplete = dict(legacy_rules)
            incomplete.pop('daily_limit')
            with self.assertRaises(ValueError):
                validate(incomplete)

    def test_canonical_pair_and_double_no_online_storno_detection(self):
        self.assertEqual(canonical_pair('Stake', 'Synottip'), 'Stake × Synottip')
        self.assertEqual(canonical_pair('SYNOTtip', 'stake'), 'Stake × Synottip')
        self.assertEqual(canonical_pair('nike', 'fortuna'), 'FortunaSK × NikeSK')
        self.assertEqual(canonical_pair('NikéSK', 'Stake'), 'NikeSK × Stake')
        self.assertEqual(canonical_pair('NIKÉ', 'fortuna'), 'FortunaSK × NikeSK')
        for variant in ('Stake × Synottip', 'Stake x Synottip', 'SYNOTtip X stake', 'stake|synottip', 'synottip / stake'):
            self.assertEqual(normalize_pair(variant), 'Stake × Synottip')
        for bad in ('Stake', 'Stake × Stake', 'A × B × C', '', ' × ', 123):
            with self.assertRaises(ValueError):
                normalize_pair(bad)

        # Explicit Stake x SYNOTtip and alias forms
        self.assertTrue(is_double_no_online_storno(['Stake', 'Synottip']))
        self.assertTrue(is_double_no_online_storno(['stake', 'SYNOTtip']))
        self.assertTrue(is_double_no_online_storno('Stake x Synottip'))
        # Online-storno bookmaker paired with non-online-storno bookmaker is NOT double-no-storno
        self.assertFalse(is_double_no_online_storno(['FortunaSK', 'Synottip']))
        self.assertFalse(is_double_no_online_storno(['FortunaSK', 'Stake']))
        self.assertFalse(is_double_no_online_storno(['Tipos', 'Stake']))
        self.assertFalse(is_double_no_online_storno(['FortunaSK', 'NikeSK']))
        self.assertFalse(is_double_no_online_storno(['TipsportSK', 'MonacoBetSK']))
        # General detection from storno capabilities (including unknown/unverified books & 3-leg)
        self.assertTrue(is_double_no_online_storno(['Bet365', 'Stake']))
        self.assertTrue(is_double_no_online_storno(['BookA', 'BookB']))
        self.assertTrue(is_double_no_online_storno(['FortunaSK', 'Stake', 'Synottip']))
        self.assertFalse(is_double_no_online_storno(['FortunaSK', 'NikeSK', 'Stake']))
        self.assertFalse(is_double_no_online_storno(['Stake', 'Stake']))
        self.assertFalse(is_double_no_online_storno([]))
        custom_map = {
            'AlphaBook': {'online_storno': False, 'window_minutes': None},
            'BetaBook': {'online_storno': False, 'window_minutes': None},
            'GammaBook': {'online_storno': True, 'window_minutes': 5},
        }
        self.assertTrue(is_double_no_online_storno(['AlphaBook', 'BetaBook'], storno_map=custom_map))
        self.assertFalse(is_double_no_online_storno(['AlphaBook', 'GammaBook'], storno_map=custom_map))

    def test_evaluate_pair_risk_warn_block_and_overrides(self):
        # Default safe policy warns on Stake x SYNOTtip and general double-no-storno pairs
        blocks, warns = evaluate_pair_risk(['Stake', 'Synottip'], DEFAULTS)
        self.assertEqual(blocks, [])
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]['field'], 'policy_pair_double_no_storno_warn')
        self.assertEqual(warns[0]['severity'], 'warn')
        self.assertEqual(warns[0]['pair'], 'Stake × Synottip')
        self.assertEqual(warns[0]['books'], ['Stake', 'Synottip'])
        self.assertIn('online storna', warns[0]['message'])
        self.assertIn('nehedgovaná expozícia', warns[0]['message'])
        self.assertNotIn('simulácia', warns[0]['message'])

        blocks_gen, warns_gen = evaluate_pair_risk(['Bet365', 'Stake'], DEFAULTS)
        self.assertEqual(blocks_gen, [])
        self.assertEqual(len(warns_gen), 1)
        self.assertEqual(warns_gen[0]['field'], 'policy_pair_double_no_storno_warn')
        self.assertEqual(warns_gen[0]['pair'], 'Bet365 × Stake')

        # Online-storno pairs produce neither blocks nor warnings
        self.assertEqual(evaluate_pair_risk(['FortunaSK', 'NikeSK'], DEFAULTS), ([], []))
        self.assertEqual(evaluate_pair_risk(['FortunaSK', 'Synottip'], DEFAULTS), ([], []))
        self.assertEqual(evaluate_pair_risk(['Tipos', 'Stake'], DEFAULTS), ([], []))

        # Opt-in global block blocks both Stake x SYNOTtip and general double-no-storno pairs
        block_pol = validate({**LEGACY_DEFAULTS, 'double_no_storno_action': 'block'})
        b1, w1 = evaluate_pair_risk(['stake', 'SYNOTtip'], block_pol)
        self.assertEqual(w1, [])
        self.assertEqual(len(b1), 1)
        self.assertEqual(b1[0]['field'], 'policy_pair_double_no_storno_block')
        self.assertEqual(b1[0]['severity'], 'block')
        self.assertEqual(b1[0]['pair'], 'Stake × Synottip')

        b2, w2 = evaluate_pair_risk(['Bet365', 'Stake'], block_pol)
        self.assertEqual(w2, [])
        self.assertEqual(b2[0]['field'], 'policy_pair_double_no_storno_block')
        self.assertEqual(evaluate_pair_risk(['FortunaSK', 'Synottip'], block_pol), ([], []))

        # Explicit blocked_pairs blocks arbitrary pairs even when global action is warn
        explicit_pol = validate({**LEGACY_DEFAULTS, 'blocked_pairs': ['tipos x stake']})
        self.assertEqual(explicit_pol['blocked_pairs'], ['Stake × Tipos'])
        b3, w3 = evaluate_pair_risk(['Stake', 'Tipos'], explicit_pol)
        self.assertEqual(w3, [])
        self.assertEqual(b3[0]['field'], 'policy_pair_blocked')
        self.assertEqual(b3[0]['pair'], 'Stake × Tipos')
        self.assertFalse(b3[0]['double_no_online_storno'])

        # pair_risk_overrides: allow, warn, block
        allow_pol = validate({
            **LEGACY_DEFAULTS,
            'double_no_storno_action': 'block',
            'pair_risk_overrides': {'synottip x stake': 'allow'},
        })
        self.assertEqual(evaluate_pair_risk(['Stake', 'Synottip'], allow_pol), ([], []))

        downgrade_pol = validate({
            **LEGACY_DEFAULTS,
            'double_no_storno_action': 'block',
            'pair_risk_overrides': {'Stake × Synottip': 'warn'},
        })
        bd, wd = evaluate_pair_risk(['Stake', 'Synottip'], downgrade_pol)
        self.assertEqual(bd, [])
        self.assertEqual(wd[0]['field'], 'policy_pair_double_no_storno_warn')

        upgrade_pol = validate({
            **LEGACY_DEFAULTS,
            'double_no_storno_action': 'warn',
            'pair_risk_overrides': {'Stake × Synottip': 'block', 'Stake × Tipos': 'warn'},
        })
        bu, wu = evaluate_pair_risk(['Stake', 'Synottip'], upgrade_pol)
        self.assertEqual(wu, [])
        self.assertEqual(bu[0]['field'], 'policy_pair_blocked')
        bt, wt = evaluate_pair_risk(['Stake', 'Tipos'], upgrade_pol)
        self.assertEqual(bt, [])
        self.assertEqual(wt[0]['field'], 'policy_pair_warn')

        # Fail-closed: explicit blocked_pairs still blocks even if override says allow
        conflict_pol = validate({
            **LEGACY_DEFAULTS,
            'blocked_pairs': ['Stake × Synottip'],
            'pair_risk_overrides': {'Stake × Synottip': 'allow'},
        })
        bc, wc = evaluate_pair_risk(['Stake', 'Synottip'], conflict_pol)
        self.assertEqual(wc, [])
        self.assertEqual(bc[0]['field'], 'policy_pair_blocked')

    def test_latency_cutoffs_and_validation_edges(self):
        # Default 10s soft / 15s hard cutoffs
        for ok_age in (None, -1.0, 0.0, 5.0, 10.0, float('nan'), float('inf'), True):
            self.assertEqual(evaluate_latency_cutoff(ok_age, DEFAULTS), [])

        soft_w = evaluate_latency_cutoff(10.5, DEFAULTS)
        self.assertEqual(len(soft_w), 1)
        self.assertEqual(soft_w[0]['field'], 'policy_latency_soft_warn')
        self.assertEqual(soft_w[0]['severity'], 'warn')
        self.assertEqual(soft_w[0]['age_kind'], 'confirmed')
        self.assertEqual(soft_w[0]['age_sec'], 10.5)
        self.assertEqual(soft_w[0]['age_label'], '11 s')
        self.assertEqual(soft_w[0]['threshold_sec'], 10.0)
        self.assertIn('11 s', soft_w[0]['message'])
        self.assertIn('spomaľuje sa', soft_w[0]['message'])
        self.assertNotIn('simulácia', soft_w[0]['message'])

        # Boundary 10.2s rounds to 10s -> must NOT emit self-contradictory "10 s" + "(> 10 s)"
        soft_edge = evaluate_latency_cutoff(10.2, DEFAULTS)
        self.assertEqual(soft_edge[0]['field'], 'policy_latency_soft_warn')
        self.assertEqual(soft_edge[0]['age_label'], '10 s')
        self.assertNotIn('pred 10 s', soft_edge[0]['message'])
        self.assertIn('spomaľuje sa (> 10 s)', soft_edge[0]['message'])

        # Boundary 15.0s is still soft (>10, not >15); 15.01s escalates to single hard warning
        # without tautological "15 s > 15 s"
        self.assertEqual(evaluate_latency_cutoff(15.0, DEFAULTS)[0]['field'], 'policy_latency_soft_warn')
        hard_w = evaluate_latency_cutoff(15.01, DEFAULTS)
        self.assertEqual(len(hard_w), 1)
        self.assertEqual(hard_w[0]['field'], 'policy_latency_hard_warn')
        self.assertEqual(hard_w[0]['severity'], 'hard_warn')
        self.assertEqual(hard_w[0]['age_kind'], 'confirmed')
        self.assertEqual(hard_w[0]['age_label'], '15 s')
        self.assertEqual(hard_w[0]['threshold_sec'], 15.0)
        self.assertEqual(hard_w[0]['breakeven_sim_sec'], 19.0)
        self.assertIn('Potvrdenie vypršalo (> 15 s)', hard_w[0]['message'])
        self.assertNotIn('15 s > 15 s', hard_w[0]['message'])
        self.assertNotIn('simulácia', hard_w[0]['message'])
        self.assertNotIn('15.01', hard_w[0]['message'])

        # Large confirmed age formats cleanly ("2 m 30 s"), never raw float "150.34"
        long_w = evaluate_latency_cutoff(150.34, DEFAULTS)
        self.assertEqual(long_w[0]['age_label'], '2 m 30 s')
        self.assertIn('2 m 30 s', long_w[0]['message'])
        self.assertNotIn('150.34', long_w[0]['message'])

        # Passive catalog quote age NEVER fires a reaction-window alarm
        for passive_kind in ('passive', 'catalog', 'passive_catalog'):
            self.assertEqual(evaluate_latency_cutoff(150.34, DEFAULTS, age_kind=passive_kind), [])
            self.assertEqual(evaluate_latency_cutoff(12.5, DEFAULTS, age_kind=passive_kind), [])

        # Disabling cutoffs via 0
        soft_off = validate({**LEGACY_DEFAULTS, 'latency_warn_soft_sec': 0, 'latency_warn_hard_sec': 15.0})
        self.assertEqual(evaluate_latency_cutoff(12.0, soft_off), [])
        self.assertEqual(evaluate_latency_cutoff(16.0, soft_off)[0]['field'], 'policy_latency_hard_warn')

        hard_off = validate({**LEGACY_DEFAULTS, 'latency_warn_soft_sec': 10.0, 'latency_warn_hard_sec': 0})
        self.assertEqual(evaluate_latency_cutoff(22.0, hard_off)[0]['field'], 'policy_latency_soft_warn')

        both_off = validate({**LEGACY_DEFAULTS, 'latency_warn_soft_sec': 0, 'latency_warn_hard_sec': 0})
        self.assertEqual(evaluate_latency_cutoff(25.0, both_off), [])

        equal_cutoffs = validate({**LEGACY_DEFAULTS, 'latency_warn_soft_sec': 12.0, 'latency_warn_hard_sec': 12.0})
        self.assertEqual(evaluate_latency_cutoff(12.1, equal_cutoffs)[0]['field'], 'policy_latency_hard_warn')

        # Validation rejects invalid values for all 5 new fields
        invalid_cases = [
            {'double_no_storno_action': 'ignore'},
            {'double_no_storno_action': None},
            {'blocked_pairs': 'Stake × Synottip'},
            {'blocked_pairs': ['Stake']},
            {'blocked_pairs': ['Stake × Stake']},
            {'pair_risk_overrides': ['Stake × Synottip']},
            {'pair_risk_overrides': {'Stake × Synottip': 'deny'}},
            {'pair_risk_overrides': {'Stake x Synottip': 'warn', 'Synottip × Stake': 'block'}},
            {'latency_warn_soft_sec': -1},
            {'latency_warn_soft_sec': True},
            {'latency_warn_soft_sec': float('nan')},
            {'latency_warn_soft_sec': 301},
            {'latency_warn_soft_sec': 10.123},
            {'latency_warn_hard_sec': 601},
            {'latency_warn_hard_sec': float('inf')},
            {'latency_warn_soft_sec': 16.0, 'latency_warn_hard_sec': 12.0},
        ]
        for extra in invalid_cases:
            with self.assertRaises(ValueError, msg=f'expected ValueError for {extra}'):
                validate({**LEGACY_DEFAULTS, **extra})

    def test_presets_apply_per_field_editability_and_zero_stake_mutation(self):
        payload = presets_payload()
        self.assertEqual([p['id'] for p in payload['presets']], ['default', 'conservative', 'balanced'])
        self.assertEqual(payload['double_no_storno_pairs'], ['Stake × Synottip'])
        self.assertEqual(payload['defaults'], DEFAULTS)
        self.assertEqual(set(payload['bookmaker_storno'].keys()), set(BOOKMAKER_STORNO.keys()))
        for bk, info in payload['bookmaker_storno'].items():
            self.assertIsInstance(info['online_storno'], bool)
            self.assertTrue(info['window_minutes'] is None or isinstance(info['window_minutes'], int))

        for pid in ('default', 'conservative', 'balanced'):
            p = PRESETS[pid]
            self.assertIn('label', p)
            self.assertIn('description', p)
            self.assertIn('evidence_note', p)
            self.assertNotIn('stake', p['rules'])
            self.assertEqual(validate(p['rules']), p['rules'])

        self.assertEqual(PRESETS['default']['rules']['daily_limit'], 4)
        self.assertEqual(PRESETS['default']['rules']['spacing'], 0)
        self.assertEqual(PRESETS['default']['rules']['double_no_storno_action'], 'warn')
        self.assertEqual(PRESETS['conservative']['rules']['daily_limit'], 4)
        self.assertEqual(PRESETS['conservative']['rules']['spacing'], 15)
        self.assertEqual(PRESETS['conservative']['rules']['double_no_storno_action'], 'block')
        self.assertEqual(PRESETS['conservative']['rules']['blocked_pairs'], ['Stake × Synottip'])
        self.assertEqual(PRESETS['balanced']['rules']['daily_limit'], 8)
        self.assertEqual(PRESETS['balanced']['rules']['spacing'], 45)
        self.assertEqual(PRESETS['balanced']['rules']['double_no_storno_action'], 'warn')

        # Applying presets never mutates owner persisted file or 25 EUR stake, and remains editable.
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=d + '/stake'):
            path = Path(d) / 'stake'
            initial_json = json.dumps({'total_stake': 25})
            path.write_text(initial_json, encoding='utf-8')

            cur = policy()
            self.assertEqual(cur['stake'], 25)
            applied_with_cur = apply_preset('balanced', cur)
            self.assertEqual(applied_with_cur['stake'], 25)
            self.assertEqual(applied_with_cur['daily_limit'], 8)
            self.assertEqual(applied_with_cur['spacing'], 45)
            self.assertEqual(cur['daily_limit'], 4)  # current dict untouched
            self.assertEqual(path.read_text(encoding='utf-8'), initial_json)  # file untouched

            # Mutating returned rules after apply_preset works per-field and does not mutate PRESETS
            edited = apply_preset('conservative')
            self.assertNotIn('stake', edited)
            edited['daily_limit'] = 6
            edited['spacing'] = 30
            edited['double_no_storno_action'] = 'warn'
            edited['blocked_pairs'] = []
            edited['pair_risk_overrides'] = {'Stake × Synottip': 'allow'}
            edited['latency_warn_soft_sec'] = 8.5
            edited['latency_warn_hard_sec'] = 14.0
            validated_edited = validate(edited)
            self.assertEqual(PRESETS['conservative']['rules']['daily_limit'], 4)
            self.assertEqual(PRESETS['conservative']['rules']['blocked_pairs'], ['Stake × Synottip'])

            # Explicit save with owner stake 25 persists the edited fields cleanly
            total_stake(25, execution=validated_edited)
            self.assertEqual(total_stake(), 25.0)
            reloaded = policy()
            self.assertEqual(reloaded, dict(validated_edited, stake=25))

        with self.assertRaises(ValueError):
            apply_preset('nonexistent')
        with self.assertRaises(ValueError):
            apply_preset('balanced', current='bad')

