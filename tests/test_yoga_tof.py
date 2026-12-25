"""Regression tests using synthetic reports and mock KDE controls."""
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'yoga-tof.py'
NEAR = (2, 4, 500, 99, 1)
FAR = (2, 4, 1300, 60, 0)
MISSING = (2, 4, 0, 0, 0)


class YogaTests(unittest.TestCase):
    def setUp(self):
        # Use the function globals to isolate configuration from the host.
        self.app = runpy.run_path(str(APP))['settings'].__globals__
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / 'settings/config.toml'
        self.app['CONFIG'] = self.config
        self.config.parent.mkdir()

    def test_defaults_and_upgrades(self):
        self.assertEqual(self.app['ensure_config'](), self.app['settings']({}))
        self.assertEqual(self.config.read_bytes(), (ROOT / 'config.toml').read_bytes())
        custom = '[lighting]\ndim_percent = 64\n'
        self.config.write_text(custom)
        self.assertEqual(self.app['ensure_config']()['dim_percent'], 64)
        self.assertEqual(self.config.read_text(), custom)
        self.assertNotIn(self.config, self.app['managed_files']())

    def test_invalid_config(self):
        for text in ('[unknown]', '[lighting]\ndim_percent=0', '[lighting]\ndim_percent=101',
                     '[presence]\nnear_raw=1100', '[presence]\nlock_delay_seconds=5',
                     '[lighting]\nkeyboard_far_percent=true', '[presence]\nfar_raw=3.0',
                     '[presence]\nlock_delay=30', '[presence'):
            with self.subTest(text=text):
                self.config.write_text(text)
                with self.assertRaises(ValueError):
                    self.app['load_config']()

    def test_custom_thresholds_and_delay(self):
        self.config.write_text('[presence]\nnear_raw=600\nfar_raw=950\nlock_delay_seconds=9\n')
        self.app['load_config']()
        classify = self.app['classify']
        self.assertEqual(classify((2, 4, 601, 98, 1)), 'between')
        self.assertEqual(classify((2, 4, 950, 75, 0)), 'far')
        policy = self.app['Presence']()
        events = [policy.update(i, r, True) for i, r in enumerate([NEAR]*2 + [FAR]*10)]
        self.assertEqual(events[1], 'ready')
        self.assertEqual(events[6], 'warn')
        self.assertEqual(events[11], 'depart')
        self.assertNotIn('depart', events[:-1])

    def test_dropout_and_activity_interrupt_lock(self):
        policy = self.app['Presence']()
        reports = [NEAR]*2 + [FAR]*10 + [MISSING]*60 + [FAR]*18
        events = [policy.update(i, r, i != 80) for i, r in enumerate(reports)]
        self.assertNotIn('depart', events)

    def test_lighting_and_unknown_readings(self):
        self.config.write_text('[lighting]\ndim_percent=60\nkeyboard_near_percent=75\n'
                               'keyboard_between_percent=25\nkeyboard_far_percent=50\n')
        self.app['load_config']()
        panel, keys = Mock(maximum=100), Mock(maximum=4)
        panel.get.return_value = 80
        keys.get.return_value = 0
        with patch.dict(self.app, Screen=lambda: panel, Keyboard=lambda: keys):
            light = self.app['Lighting']()
            for mode in ('near', 'between', 'far'):
                light.observe(mode, True, 0)
                light.observe(mode, True, 1)
            light.off = True
            for t in range(2, 62):
                light.observe('invalid', True, t)
            self.assertTrue(light.off)
            panel.set.assert_called_once_with(48)
            self.assertEqual([x.args[0] for x in keys.set.call_args_list], [3, 1, 2])


if __name__ == '__main__':
    unittest.main()
