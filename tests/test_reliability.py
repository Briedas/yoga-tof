"""Simulate delayed sensor reports, KDE errors and upgrades without a desktop."""
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, call, patch

SCRIPT = Path(__file__).resolve().parents[1] / 'yoga-tof.py'
NEAR = (2, 4, 500, 99, 1)
FAR = (2, 4, 1300, 60, 0)
UNCERTAIN = (2, 4, 1300, 85, 1)


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.app = runpy.run_path(str(SCRIPT))['settings'].__globals__
        self.panel = Mock(maximum=100)
        self.panel.get.return_value = 80
        self.keys = Mock(maximum=4)
        self.keys.get.return_value = 4
        with patch.dict(self.app, Screen=lambda: self.panel, Keyboard=lambda: self.keys):
            self.light = self.app['Lighting']()

    def test_unconfirmed_far_cannot_prime_lock(self):
        policy = self.app['Presence']()
        reports = [NEAR]*2 + [UNCERTAIN]*20 + [FAR]*16
        events = [policy.update(i, r, True) for i, r in enumerate(reports)]
        self.assertNotIn('warn', events[:22])
        self.assertNotIn('depart', events[:-1])
        self.assertEqual(events[-1], 'depart')

    def test_uncertain_frame_breaks_countdown(self):
        policy = self.app['Presence']()
        reports = [NEAR]*2 + [FAR]*14 + [UNCERTAIN] + [FAR]*4
        self.assertNotIn('depart', [policy.update(i, r, True) for i, r in enumerate(reports)])

    def test_retry_screen_restore_after_transient_error(self):
        self.light.change('far')
        self.panel.get.return_value = 64
        self.panel.set.side_effect = [RuntimeError('busy'), None]
        self.light.activity(10)
        self.light.activity(11)
        self.assertEqual(self.panel.set.call_args_list, [call(64), call(80), call(80)])
        self.assertIsNone(self.light.original)

    def test_retry_dim_after_failed_write(self):
        self.panel.set.side_effect = [RuntimeError('busy'), None]
        for t in range(7):
            self.light.observe('between', True, t)
        self.assertEqual(self.panel.set.call_args_list, [call(64), call(64)])
        self.assertEqual(self.light.original, 80)

    def test_manual_brightness_change_is_preserved(self):
        self.light.change('between')
        self.panel.get.return_value = 45
        self.light.activity(10)
        self.light.restore()
        self.panel.set.assert_called_once_with(64)

    def test_keyboard_error_does_not_repeat_panel_write(self):
        self.keys.set.side_effect = [RuntimeError('busy'), None]
        for t in range(7):
            self.light.observe('far', True, t)
        self.assertEqual(self.keys.set.call_args_list, [call(0), call(0)])
        self.panel.set.assert_called_once_with(64)

    def test_disabled_startup_and_pause_survive_upgrade(self):
        app = self.app
        unit, tray = app['UNIT'], app['TRAY']
        before = {unit: dict(LoadState='loaded', UnitFileState='disabled', ActiveState='inactive'),
                  tray: dict(LoadState='loaded', UnitFileState='enabled', ActiveState='active')}
        ctl = Mock()
        with patch.dict(app, session=Mock(), available=lambda _: True, kde=lambda _: False,
                        find_device=lambda: (None, None), ensure_config=Mock(), ctl=ctl,
                        previous_files=lambda files: files, install_access=Mock(return_value=False),
                        properties=before.get, put_files=Mock(), show_status=Mock(),
                        time=Mock(), subprocess=Mock(), sys=Mock()):
            app['install']()
        self.assertFalse(any(unit in c.args for c in ctl.call_args_list))
        ctl.assert_any_call('restart', tray)

    def test_inactive_session_never_writes_to_sensor(self):
        available = Mock(side_effect=[False, StopIteration])
        with patch.dict(self.app, available=available, sample=Mock(), kde=Mock(),
                        time=Mock(), publish=Mock()):
            with self.assertRaises(StopIteration):
                self.app['monitor_loop'](0, None, Mock(), self.app['Presence'](), self.light)
            self.app['sample'].assert_not_called()
            self.app['kde'].assert_not_called()

    def test_display_off_requires_a_fresh_report_and_confirmed_lock(self):
        for report, active, locked, elapsed, expected in (
                (FAR, True, True, 0.1, True),
                (FAR, True, True, 3, False),
                (FAR, True, False, 0.1, False),
                (FAR, False, True, 0.1, False),
                (NEAR, True, True, 0.1, False),
                (UNCERTAIN, True, True, 0.1, False)):
            with self.subTest(report=report, active=active, locked=locked, elapsed=elapsed):
                self.light.off = False
                clock, power = Mock(), Mock()
                clock.clock_gettime.side_effect = [0, elapsed]
                with patch.dict(self.app, sample=lambda *_: report, available=lambda _: active,
                                kde=lambda _: locked, time=clock, power_off=power):
                    self.light.dark(0, None)
                self.assertEqual(self.light.off, expected)
                self.assertEqual(power.call_count, int(expected))

    def test_timed_out_write_that_reached_hardware_is_not_reapplied(self):
        def dim(value):
            self.panel.get.return_value = value
            raise RuntimeError('timeout')
        self.panel.set.side_effect = dim
        for t in range(10):
            self.light.observe('far', True, t)
        self.panel.set.assert_called_once_with(64)
        self.panel.set.side_effect = None
        self.light.activity(11)
        self.panel.set.assert_called_with(80)

    def test_tray_coalesces_signals_and_can_fall_back(self):
        gio, glib, refresh = Mock(), Mock(), Mock()
        glib.Error = RuntimeError
        conn = self.app['watch_unit'](gio, glib, refresh)
        args = conn.signal_subscribe.call_args.args
        self.assertEqual(args[3], '/org/freedesktop/systemd1/unit/yoga_2dtof_2eservice')
        for _ in range(3):
            args[-1]()
        glib.timeout_add.assert_called_once()
        self.assertFalse(glib.timeout_add.call_args.args[1]())
        refresh.assert_called_once()
        gio.bus_get_sync.side_effect = RuntimeError('offline')
        self.assertIsNone(self.app['watch_unit'](gio, glib, refresh))

    def test_fresh_install_enables_both_units(self):
        app, ctl = self.app, Mock()
        with patch.dict(app, session=Mock(), available=lambda _: True, kde=lambda _: False,
                        find_device=lambda: (None, None), ensure_config=Mock(), ctl=ctl,
                        previous_files=lambda files: dict.fromkeys(files), install_access=Mock(),
                        properties=lambda _: {'LoadState': 'not-found'}, put_files=Mock(),
                        show_status=Mock(), subprocess=Mock(), sys=Mock()):
            app['install']()
        for name in (app['UNIT'], app['TRAY']):
            ctl.assert_any_call('enable', name)
            ctl.assert_any_call('restart', name)
            ctl.assert_any_call('is-active', name)
