"""Tray and preferences tests without a live KDE session or sensor."""
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree

APP = Path(__file__).resolve().parents[1] / 'yoga-tof.py'


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.app = runpy.run_path(str(APP))['settings'].__globals__
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conf = self.root / 'config.toml'
        self.app['CONFIG'] = self.conf
        self.defaults = self.app['settings']({})
        self.old = self.app['preferences_bytes'](self.defaults)
        self.conf.write_bytes(self.old)
        self.values = dict(self.defaults, near_raw=550, dim_percent=65)

    def test_icon_states(self):
        choose = self.app['tray_state']
        for status, icon in [('NEAR', 'near'), ('BETWEEN', 'between'), ('FAR', 'far'),
                             ('UNKNOWN', 'unknown'), ('Waiting for an active session', 'unknown')]:
            self.assertEqual(choose({'ActiveState': 'active', 'StatusText': status}), icon)
        self.assertEqual(choose({'ActiveState': 'inactive', 'StatusText': 'NEAR'}), 'paused')
        self.assertEqual(choose({'ActiveState': 'failed', 'StatusText': 'FAR'}), 'unknown')
        icons = self.app['write_tray_icons'](self.root)
        self.assertEqual(set(icons), set(self.app['TRAY_STYLES']))
        for file in icons.values():
            self.assertEqual(ElementTree.parse(file).getroot().tag, '{http://www.w3.org/2000/svg}svg')
        self.assertNotEqual(Path(icons['near']).read_bytes(), Path(icons['far']).read_bytes())

    def test_save_while_running(self):
        ctl = Mock()
        with patch.dict(self.app, properties=lambda _: {'ActiveState': 'active'}, ctl=ctl):
            self.app['apply_preferences'](self.values, self.old)
        self.assertEqual(self.app['read_config'](self.conf), self.values)
        ctl.assert_called_once_with('restart', self.app['UNIT'])

    def test_save_while_paused(self):
        ctl = Mock()
        with patch.dict(self.app, properties=lambda _: {'ActiveState': 'inactive'}, ctl=ctl):
            self.app['apply_preferences'](self.values, self.old)
        self.assertEqual(self.app['read_config'](self.conf), self.values)
        ctl.assert_not_called()

    def test_validation_and_external_edit(self):
        ctl = Mock()
        with patch.dict(self.app, ctl=ctl, properties=Mock()):
            with self.assertRaises(ValueError):
                self.app['apply_preferences'](dict(self.values, near_raw=1200), self.old)
            self.assertEqual(self.conf.read_bytes(), self.old)
            self.conf.write_bytes(self.old + b'\n# External edit\n')
            with self.assertRaisesRegex(RuntimeError, 'externally'):
                self.app['apply_preferences'](self.values, self.old)
        self.assertTrue(self.conf.read_bytes().endswith(b'# External edit\n'))
        ctl.assert_not_called()

    def test_restart_failure_rolls_back(self):
        ctl = Mock(side_effect=[RuntimeError('test restart failure'), None])
        with patch.dict(self.app, properties=lambda _: {'ActiveState': 'active'}, ctl=ctl):
            with self.assertRaisesRegex(RuntimeError, 'Previous settings restored'):
                self.app['apply_preferences'](self.values, self.old)
        self.assertEqual(self.conf.read_bytes(), self.old)
        self.assertEqual(ctl.call_count, 2)

    def test_settings_dialog_fields_and_save(self):
        gtk = Mock()
        gtk.ResponseType.OK = 1
        gtk.ResponseType.CANCEL = 0
        dialog = gtk.Dialog.return_value
        dialog.run.return_value = gtk.ResponseType.OK
        spins = []
        def spin(low, high, step):
            field = Mock()
            field.get_value_as_int.side_effect = lambda: field.set_value.call_args.args[0]
            spins.append((low, high, field))
            return field
        gtk.SpinButton.new_with_range.side_effect = spin
        apply = Mock()
        with patch.dict(self.app, apply_preferences=apply):
            self.app['preferences_dialog'](gtk)
            self.assertEqual(len(spins), len(self.defaults))
            apply.assert_not_called()
            dialog.destroy.assert_called_once()
            dialog.destroy.reset_mock()
            spins.clear()
            def edit():
                spins[2][2].get_value_as_int.return_value = 30
                spins[2][2].get_value_as_int.side_effect = None
                spins[3][2].get_value_as_int.side_effect = None
                spins[3][2].get_value_as_int.return_value = 20
                return gtk.ResponseType.OK
            dialog.run.side_effect = edit
            self.app['preferences_dialog'](gtk)
            apply.assert_called_once_with(dict(self.defaults, lock_delay_seconds=30,
                                              idle_delay_seconds=20), self.old)
            dialog.destroy.assert_called_once()

    def test_tray_menu_callbacks(self):
        state = {'ActiveState': 'active', 'UnitFileState': 'enabled', 'StatusText': 'NEAR'}
        calls = []
        class Item:
            def __init__(self, label=''):
                self.label = label
                self.items = []
            def set_label(self, label): self.label = label
            def append(self, item): self.items.append(item)
            def connect(self, event, callback): self.click = callback
            def set_sensitive(self, value): pass
            def show_all(self): pass

        gtk = Mock()
        gtk.Menu = Item
        gtk.MenuItem.new_with_label = Item
        gtk.SeparatorMenuItem = Item
        indicator, glib = Mock(), Mock()
        instance = indicator.Indicator.new.return_value
        glib.timeout_add.side_effect = lambda _, callback: callback()
        def ctl(*args):
            calls.append(args)
            if args[0] == 'stop':
                state['ActiveState'] = 'inactive'
            elif args[0] == 'start':
                state['ActiveState'] = 'active'
        settings_dialog = Mock()
        icons = self.app['write_tray_icons'](self.root)
        with patch.dict(self.app, properties=lambda _: state.copy(), ctl=ctl,
                        preferences_dialog=settings_dialog):
            self.app['tray_menu'](indicator, glib, gtk, str(self.root), icons)
            menu = instance.set_menu.call_args.args[0]
            title, _, settings_item, toggle, restart, auto, _, exit_item = menu.items
            self.assertIn('NEAR', title.label)
            self.assertEqual(toggle.label, 'Pause')
            instance.set_icon_full.assert_called_with(icons['near'], 'Yoga ToF · Near')
            refresh = glib.timeout_add_seconds.call_args.args[1]
            state['StatusText'] = 'FAR'
            refresh()
            instance.set_icon_full.assert_called_with(icons['far'], 'Yoga ToF · Far')
            state['StatusText'] = 'UNKNOWN'
            refresh()
            instance.set_icon_full.assert_called_with(icons['unknown'], 'Yoga ToF · Unknown')
            settings_item.click()
            settings_dialog.assert_called_once_with(gtk)
            toggle.click()
            self.assertEqual(toggle.label, 'Resume')
            toggle.click()
            self.assertEqual(toggle.label, 'Pause')
            exit_item.click()
            gtk.main_quit.assert_called_once()
            self.assertEqual(state['ActiveState'], 'inactive')
        self.assertEqual(calls, [('stop', '--no-block', self.app['UNIT']), ('start', '--no-block', self.app['UNIT']), ('stop', self.app['UNIT'])])


if __name__ == '__main__':
    unittest.main()
