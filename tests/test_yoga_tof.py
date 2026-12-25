"""Regression tests using synthetic reports and mock KDE controls."""
from pathlib import Path
import runpy
import socket
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'yoga-tof.py'
NEAR = (2, 4, 500, 99, 1)
BETWEEN = (2, 4, 900, 95, 1)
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
        self.assertEqual(self.app['ensure_config']()['idle_delay_seconds'], 10)
        self.assertEqual(self.config.read_text(), custom)
        self.assertNotIn(self.config, self.app['managed_files']())

    def test_invalid_config(self):
        for text in ('[unknown]', '[lighting]\ndim_percent=0', '[lighting]\ndim_percent=101',
                     '[presence]\nnear_raw=1100', '[presence]\nlock_delay_seconds=5',
                     '[presence]\nidle_delay_seconds=2', '[presence]\nidle_delay_seconds=61',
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
            for t, mode in enumerate(['near'] * 2 + ['between'] * 6 + ['far'] * 6):
                light.observe(mode, True, t)
            light.off = True
            for t in range(14, 74):
                light.observe('invalid', True, t)
            self.assertTrue(light.off)
            panel.set.assert_called_once_with(48)
            self.assertEqual([x.args[0] for x in keys.set.call_args_list], [3, 1, 2])

    def lighting(self):
        panel, keys = Mock(maximum=100), Mock(maximum=4)
        panel.get.return_value = 80
        keys.get.return_value = 4
        with patch.dict(self.app, Screen=lambda: panel, Keyboard=lambda: keys):
            light = self.app['Lighting']()
        light.observe('near', True, 0)
        light.observe('near', True, 1)
        return light

    def test_seated_dropouts_do_not_dim(self):
        light = self.lighting()
        weak_near = (2, 4, 510, 64, 0)
        uncertain_far = (2, 4, 1350, 80, 1)
        reports = ([weak_near] * 8 + [BETWEEN] * 5 + [FAR] * 5 +
                   [uncertain_far] * 8 + [FAR] * 4 + [MISSING] + [FAR] * 4 + [NEAR] * 2)
        for t, report in enumerate(reports, 2):
            light.observe(self.app['classify'](report), True, t)
        self.assertEqual(light.mode, 'near')
        light.panel.set.assert_not_called()
        light.keys.set.assert_not_called()

    def test_input_prevents_dimming_and_restores_immediately(self):
        self.app['prefs']['dim_percent'] = 20
        light = self.lighting()
        for t, mode in enumerate(['between'] * 9 + ['far'] * 9, 2):
            light.observe(mode, False, t)
        light.panel.set.assert_not_called()
        for t in range(20, 26):
            light.observe('far', True, t)
        self.assertEqual(light.mode, 'far')
        light.keys.set.assert_called_once_with(0)
        light.panel.set.assert_called_once_with(16)
        light.panel.get.return_value = 16
        light.keys.get.return_value = 0
        light.observe('invalid', False, 26)
        self.assertEqual(light.mode, 'near')
        light.panel.set.assert_called_with(80)
        light.keys.set.assert_called_with(4)

    def test_input_cannot_wake_owned_lock(self):
        light = self.lighting()
        light.off = True
        with patch.dict(self.app, wake=Mock()) as env:
            for t in range(2, 10):
                light.observe('far', False, t)
            light.observe('near', False, 10)
            env['wake'].assert_not_called()
            light.observe('near', False, 11)
            env['wake'].assert_called_once_with()

    def test_activity_at_dim_boundary_cancels_both_lights(self):
        light = self.lighting()
        for t in range(2, 7):
            light.observe('far', True, t)
        light.observe('far', True, 7, still_idle=lambda: False)
        for t in range(8, 13):
            light.observe('far', True, t)
        self.assertEqual(light.mode, 'near')
        light.panel.set.assert_not_called()
        light.keys.set.assert_not_called()

    def test_wayland_resume_restores_before_next_sensor_read(self):
        light = self.lighting()
        for t in range(2, 8):
            light.observe('far', True, t)
        light.panel.get.return_value = 64
        light.keys.get.return_value = 0
        idle = self.app['Idle'].__new__(self.app['Idle'])
        idle.sock, compositor = socket.socketpair()
        self.addCleanup(idle.sock.close)
        self.addCleanup(compositor.close)
        idle.buffer, idle.idle = b'', False
        compositor.sendall(struct.pack('=II', 6, 8 << 16))
        def publish(label):
            self.assertEqual(label, 'FAR')
            self.assertTrue(idle.idle)
            compositor.sendall(struct.pack('=II', 6, (8 << 16) | 1))
        with patch.dict(self.app, sample=Mock(side_effect=[FAR, StopIteration]),
                        available=lambda _: True, publish=publish, kde=Mock()):
            with self.assertRaises(StopIteration):
                self.app['monitor_loop'](0, None, idle, self.app['Presence'](), light)
            self.app['kde'].assert_not_called()
        self.assertEqual(light.mode, 'near')
        light.panel.set.assert_called_with(80)
        light.keys.set.assert_called_with(4)

    def test_configured_activity_timeout_reaches_wayland(self):
        self.config.write_text('[presence]\nidle_delay_seconds=23\n')
        factory = Mock()
        with patch.dict(self.app, BACKGROUND=True, session=Mock(), available=lambda _: True,
                        kde=lambda _: False, Idle=factory, sample=Mock(), publish=Mock(),
                        monitor_loop=Mock(return_value=None)):
            self.app['monitor'](0)
        factory.assert_called_once_with(23)


if __name__ == '__main__':
    unittest.main()
