import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .owner_stake import total_stake
from .execution_policy import policy, validate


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
