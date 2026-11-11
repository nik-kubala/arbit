"""Offline testy: jednorazové úpravy .env pri aktualizácii kódu."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import env_migrations as em
from . import envfile


class EnvMigrationTests(unittest.TestCase):
    def test_applies_once_and_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / '.env'
            env.write_text('# komentár\nPULSESCORE_KEY=tajne\nOFF_SPORTS=ice-hockey\nBET365_LIST_MAX_AGE_SEC=300\n', encoding='utf-8')
            environ = {'OFF_SPORTS': 'ice-hockey'}
            with patch.object(envfile, 'ENV', env), patch.object(em, 'MIGRATIONS', [('m1', {'OFF_SPORTS': '', 'BET365_LIST_MAX_AGE_SEC': '600'})]):
                self.assertEqual(em.apply(environ), ['m1'])
                got = envfile.read()
                self.assertEqual((got['OFF_SPORTS'], got['BET365_LIST_MAX_AGE_SEC'], got['PULSESCORE_KEY'], got[em.KEY]), ('', '600', 'tajne', 'm1'))
                self.assertIn('# komentár', env.read_text(encoding='utf-8'))
                self.assertEqual(environ['OFF_SPORTS'], '', 'platí aj pre bežiaci proces')
                # používateľ hodnotu neskôr v paneli zmení -> úprava sa už neopakuje
                envfile.write({'OFF_SPORTS': 'ice-hockey'})
                self.assertEqual(em.apply({}), [])
                self.assertEqual(envfile.read()['OFF_SPORTS'], 'ice-hockey')
            with patch.object(envfile, 'ENV', env), patch.object(em, 'MIGRATIONS', [('m1', {'OFF_SPORTS': ''}), ('m2', {'X_NEW': '5'})]):
                self.assertEqual(em.apply({}), ['m2'], 'nová úprava sa pridá k už vykonaným')
                got = envfile.read()
                self.assertEqual((got['X_NEW'], got[em.KEY], got['OFF_SPORTS']), ('5', 'm1,m2', 'ice-hockey'))

    def test_without_env_file_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / '.env'
            with patch.object(envfile, 'ENV', env):
                self.assertEqual(em.apply({}), [])
                self.assertFalse(env.exists())

    def test_real_list_is_well_formed(self):
        marks = [m for m, _ in em.MIGRATIONS]
        self.assertEqual(len(marks), len(set(marks)))
        for _, vals in em.MIGRATIONS:
            for k, v in vals.items():
                self.assertRegex(k, r'^[A-Z0-9_]+$')
                self.assertIsInstance(v, str)


if __name__ == '__main__':
    unittest.main()
