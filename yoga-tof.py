#!/usr/bin/python3
# Managed by Yoga ToF 14ACN6
"""Yoga ToF for Lenovo 14ACN6 / KDE Wayland.
Run --install as a normal user for a per-user service and tray control.
The installer may request sudo to grant sensor access. --uninstall removes that rule.
Validate ~/.config/yoga-tof/config.toml with --check-config.
Use --watch to preview readings, --live for foreground mode, --check for sysfs only.
With no arguments, show sensor metadata and offer a 60-second comparison.
The service reads HID reports locally. It never uses the camera or unlocks KDE.
"""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import pwd
import select
import shlex
import signal
import socket
import struct
import sys
import time
import tomllib

# Layout of the four Sensor Custom collections, verified against this descriptor.
# Columns: Feature size, start of Model, start/end of Friendly Name, Input size.
LAYOUT = {3: (139, 13, 63, 113, 15), 4: (137, 17, 61, 111, 7),
          5: (139, 17, 61, 113, 11), 6: (143, 17, 55, 117, 7)}
DIGEST = '9ea03650611271285a255cb929ad758b9b59532ac918c15c5ebbcbd358649a4a'


def find_device():
    if os.uname().machine != 'x86_64':
        raise RuntimeError('Yoga ToF requires an x86-64 system.')
    candidates = []
    for path in Path('/sys/class/hidraw').glob('hidraw[0-9]*'):
        device = path / 'device'
        info = (device / 'uevent').read_text().splitlines()
        if 'HID_ID=0018:000017EF:0000F006' not in info:
            continue
        if 'HID_NAME=ITE5000:00 17EF:F006' not in info:
            continue
        desc = (device / 'report_descriptor').read_bytes()
        if hashlib.sha256(desc).hexdigest() != DIGEST:
            raise RuntimeError('The I²C HID descriptor does not match. The sensor was left untouched.')
        candidates.append((path, desc))
    if len(candidates) != 1:
        raise RuntimeError('Expected exactly one compatible ITE5000 controller.')
    return candidates[0]


def verify(fd, path, desc):
    st = os.fstat(fd)
    if not stat.S_ISCHR(st.st_mode) or st.st_rdev != os.makedev(
            *map(int, (path / 'dev').read_text().split(':'))):
        raise RuntimeError('The device number changed.')
    info = fcntl.ioctl(fd, 0x80084803, bytes(8))  # HIDIOCGRAWINFO
    if struct.unpack('=IHH', info) != (0x18, 0x17EF, 0xF006):
        raise RuntimeError('Unexpected HID device or bus.')
    buf = bytearray(4100)
    struct.pack_into('=I', buf, 0, len(desc))
    fcntl.ioctl(fd, 0x90044802, buf, True)  # HIDIOCGRDESC
    if struct.unpack_from('=I',buf)[0] != len(desc) or buf[4:4+len(desc)] != desc:
        raise RuntimeError('The open device has a different HID descriptor.')


def get(fd, rid, feature):
    size = LAYOUT[rid][0 if feature else -1]
    # Linux hidraw.h: HIDIOCGFEATURE (7) / HIDIOCGINPUT (10) only.
    request = 0xc0004800 | (size << 16) | (7 if feature else 10)
    data = bytearray(size)
    data[0] = rid
    got = fcntl.ioctl(fd, request, data, True)
    if got != size or data[0] != rid:
        raise ValueError(f'Report {rid} returned {got}/{size} bytes with ID {data[0]}.')
    return data


def label(data):
    value = data.decode('utf-16-le', errors='replace').split(chr(0))[0].strip()
    return ''.join(ch for ch in value if ch.isprintable()) or '?'


def describe(fd):
    for rid, (_, model, name, end, _) in LAYOUT.items():
        try:
            b = get(fd, rid, True)
            print(f'ID {rid} | {label(b[model:name])} | {label(b[name:end])} | '
                  f'report={b[2]} power={b[3]} state={b[4]}')
        except (OSError, ValueError) as err:
            print(f'ID {rid} | GET_FEATURE: {err}')


def sample(fd, rid):
    b = get(fd, rid, False)
    return (b[1], b[2], *struct.unpack_from('=' + 'I'*((len(b)-3)//4), b, 3))


def compare(fd):
    phases = ('NEAR', 'FAR', 'NEAR', 'FAR', 'NEAR')
    rows = {rid: [] for rid in LAYOUT}
    active = set(rows)
    print('0–12 s near, 12–24 s far, 24–36 s near, '
          '36–48 s far, 48–60 s near. For each far interval, step out of sensor range.')
    start = time.monotonic()
    for i, phase in enumerate(phases):
        deadline = start + i * 12
        time.sleep(max(0, deadline - time.monotonic()))
        print(f'{i*12:2} s | {phase}', flush=True)
        for rid in rows:
            rows[rid].append([])
        for mark in (5, 8, 11):
            time.sleep(max(0, deadline + mark - time.monotonic()))
            for rid in sorted(active):
                if time.monotonic() > deadline + 11.9:
                    break
                try:
                    value = sample(fd, rid)
                    if time.monotonic() < deadline + 12:
                        rows[rid][-1].append(value)
                except (ValueError, OSError) as exc:
                    print(f'ID {rid} | GET_INPUT: {exc}')
                    active.remove(rid)
            if not active:
                print('All input requests failed. Test stopped.')
                return
    print('Test complete. Columns show raw readings for NEAR / FAR / NEAR / FAR / NEAR.')
    for rid, groups in rows.items():
        if not any(groups):
            continue
        for j in range(2 + (LAYOUT[rid][-1] - 3)//4):
            title = ('state', 'event')[j] if j < 2 else f'v{j-1}'
            parts = [','.join(str(r[j]) for r in group) or '?' for group in groups]
            print(f'ID {rid} {title}: ' + ' / '.join(parts))
    print('Zero or constant readings alone cannot confirm absence.')


def number(*args):
    return struct.pack('=' + 'I' * len(args), *args)


def string(text):
    data = text.encode() + b'\0'
    return number(len(data)) + data + bytes(-len(data) % 4)


class Idle:
    """Small ext-idle-notify-v1 client. No access to keys or mouse positions."""
    def __init__(self, delay):
        display = os.environ.get('WAYLAND_DISPLAY')
        if not display:
            raise RuntimeError('No KDE Wayland display found.')
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(os.path.join(os.environ['XDG_RUNTIME_DIR'], display))
        self.buffer = b''
        self.globals = {}
        self.idle = False
        self.send(1, 1, number(2))  # wl_display.get_registry
        self.send(1, 0, number(3))  # wl_display.sync
        while self.event() != (3, 0):
            pass
        for obj, kind in [(4, 'wl_seat'), (5, 'ext_idle_notifier_v1')]:
            if kind not in self.globals:
                raise RuntimeError('KWin did not provide ' + kind)
            self.send(2, 0, number(self.globals[kind]) + string(kind) + number(1, obj))
        self.send(5, 1, number(6, delay * 1000, 4))
        self.send(1, 0, number(7))
        while self.event() != (7, 0):
            pass

    def send(self, obj, op, args):
        self.sock.sendall(number(obj, ((8 + len(args)) << 16) | op) + args)

    def need(self, count):
        while len(self.buffer) < count:
            block = self.sock.recv(16384)
            if not block:
                raise RuntimeError('The Wayland connection closed.')
            self.buffer += block

    def event(self):
        self.need(8)
        obj, code = struct.unpack_from('=II', self.buffer)
        size, op = code >> 16, code & 65535
        if size < 8 or size % 4:
            raise RuntimeError('Invalid Wayland response.')
        self.need(size)
        body, self.buffer = self.buffer[8:size], self.buffer[size:]
        if (obj, op) == (1, 0):
            raise RuntimeError('KWin rejected the request: ' + body[12:].rstrip(b'\0').decode(errors='replace'))
        if (obj, op) == (2, 0):
            name, length = struct.unpack_from('=II', body)
            kind = body[8:8+length-1].decode()
            self.globals.setdefault(kind, name)
        if (obj, op) == (2, 1) and int.from_bytes(body[:4], sys.byteorder) in (
                self.globals.get('wl_seat'), self.globals.get('ext_idle_notifier_v1')):
            raise RuntimeError('Wayland devices changed. Run the command again.')
        if obj == 6:
            self.idle = op == 0
        return obj, op

    def check(self, timeout=0):
        if self.buffer or select.select([self.sock], [], [], timeout)[0]:
            self.event()
            while self.buffer or select.select([self.sock], [], [], 0)[0]:
                self.event()
        return self.idle



# These are raw values calibrated on the near/far/near/far/near run, not verified units.
# Only numeric preferences are accepted. Device identity and permissions
# deliberately stay outside the configuration file.
CONFIG = Path.home() / '.config/yoga-tof/config.toml'
# Each entry specifies the default, minimum and maximum.
SCHEMA = {
    'presence': {
        'near_raw': (750, 100, 2999),
        'far_raw': (1100, 101, 3000),
        'lock_delay_seconds': (15, 6, 600),
        'idle_delay_seconds': (10, 3, 60),
    },
    'lighting': {
        'dim_percent': (80, 1, 100),
        'keyboard_near_percent': (100, 0, 100),
        'keyboard_between_percent': (50, 0, 100),
        'keyboard_far_percent': (0, 0, 100),
    },
}


def settings(data):
    extra = data.keys() - SCHEMA.keys()
    if extra:
        raise ValueError(f'Unknown config section or key: {sorted(extra)[0]}')
    values = {}
    for section, fields in SCHEMA.items():
        table = data.get(section, {})
        if not isinstance(table, dict):
            raise ValueError(f'Expected a [{section}] table.')
        extra = table.keys() - fields.keys()
        if extra:
            raise ValueError(f'Unknown setting: {section}.{sorted(extra)[0]}')
        for key, (default, low, high) in fields.items():
            value = table.get(key, default)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f'{section}.{key} must be an integer from {low} to {high}.')
            values[key] = value
    if values['near_raw'] >= values['far_raw']:
        raise ValueError('near_raw must be smaller than far_raw.')
    return values


def read_config(path):
    try:
        with path.open('rb') as stream:
            return settings(tomllib.load(stream))
    except ValueError as exc:
        raise ValueError(f'{path}: {exc}') from exc


def load_config():
    global prefs
    try:
        prefs = read_config(CONFIG)
    except FileNotFoundError:
        prefs = settings({})


def ensure_config():
    """Initialize preferences once. User edits survive upgrades and removal."""
    if CONFIG.exists() or CONFIG.is_symlink():
        return read_config(CONFIG)
    example = SCRIPT.with_name('config.toml')
    if example.is_file():
        template = example.read_text(encoding='utf-8')
    else:
        template = ''.join(
            f'[{section}]\n' + ''.join(f'{key} = {spec[0]}\n' for key, spec in fields.items())
            for section, fields in SCHEMA.items())
    settings(tomllib.loads(template))
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with CONFIG.open('x', encoding='utf-8') as stream:
            stream.write(template)
    except FileExistsError:
        pass
    return read_config(CONFIG)


prefs = settings({})

LID = Path('/proc/acpi/button/lid/LID0/state')


def classify(r):
    state, event, v1, v2, v3 = r
    if (state, event) != (2, 4) or not (100 <= v1 <= 3000 and 0 <= v2 <= 100 and v3 in (0, 1)):
        return 'invalid'
    if v1 <= prefs['near_raw']:
        # A weak reading at the desk is not evidence of moving farther away.
        return 'near' if v2 >= 85 and v3 == 1 else 'invalid'
    if v1 >= prefs['far_raw']:
        # Require the departure flag throughout the lighting and lock timers.
        return 'far' if v3 == 0 else 'invalid'
    return 'between'


class Presence:
    """Never infer absence from silence. An arrival must precede each departure."""
    def __init__(self):
        self.armed = False
        self.left = False
        self.since = self.last = None
        self.hits = 0
        self.warned = False

    def update(self, now, report, idle):
        label = classify(report)
        if self.last is not None and not 0 <= now - self.last <= 3:
            self.__init__()
        self.last = now
        if label == 'invalid':
            # Do not count unknown time towards a lock. A valid HID header
            # with an out-of-range value can recover without a new arrival.
            if tuple(report[:2]) != (2, 4):
                self.armed = False
            self.since = None
            self.hits = 0
            self.warned = False
            return None
        if label != 'far' or not idle:
            self.since = None
            self.warned = False
        if label == 'near':
            self.hits += 1
            if self.hits >= 2 and not self.armed:
                result = 'return' if self.left else 'ready'
                self.left, self.armed = False, True
                return result
            return None
        self.hits = 0
        if label != 'far' or not self.armed or not idle:
            return None
        if self.since is None:
            self.since = now
        elapsed = now - self.since
        if elapsed >= prefs['lock_delay_seconds']:
            self.since = None
            self.armed, self.left = False, True
            return 'depart'
        if elapsed >= prefs['lock_delay_seconds'] - 5 and not self.warned:
            self.warned = True
            return 'warn'
        return None


def session():
    uid = os.getuid()
    if not uid or os.geteuid() != uid:
        raise RuntimeError('Run KDE controls as a regular user.')
    runtime = Path('/run/user') / str(uid)
    displays = [p for p in runtime.glob('wayland-*') if p.is_socket() and p.stat().st_uid == uid]
    if runtime.stat().st_uid != uid or len(displays) != 1:
        raise RuntimeError('Expected exactly one Wayland session.')
    user = pwd.getpwuid(uid)
    os.environ.update(HOME=user.pw_dir, USER=user.pw_name, LOGNAME=user.pw_name,
                      XDG_RUNTIME_DIR=str(runtime), WAYLAND_DISPLAY=displays[0].name,
                      XDG_SESSION_TYPE='wayland', QT_QPA_PLATFORM='wayland',
                      DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(runtime / 'bus'))
    sessions = []
    for path in Path('/run/systemd/sessions').glob('[0-9]*'):
        if not path.name.isdigit():
            continue
        try:
            values = dict(line.split('=', 1) for line in path.read_text().splitlines() if '=' in line)
        except (FileNotFoundError, PermissionError):
            continue
        if all(values.get(k) == v for k,v in dict(UID=str(uid), ACTIVE='1', CLASS='user',
                TYPE='wayland', REMOTE='0', SEAT='seat0').items()):
            sessions.append(path)
    if len(sessions) != 1:
        raise RuntimeError('Expected exactly one active local KDE session.')
    return sessions[0]


def available(path):
    return ('ACTIVE=1' in path.read_text().splitlines() and
            LID.read_text().strip().split()[-1] == 'open')


def kde(method):
    if method not in ('GetActive', 'Lock', 'SimulateUserActivity'):
        raise ValueError('Unsupported KDE action.')
    name = 'org.freedesktop.ScreenSaver'
    cmd = ['/usr/bin/busctl', '--user', '--timeout=5s', 'call', name,
           '/org/freedesktop/ScreenSaver', name, method]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=7)
    if result.returncode:
        raise RuntimeError('KDE ' + method + ': ' + result.stderr.strip())
    if method == 'GetActive':
        output = result.stdout.strip()
        if output not in ('b true', 'b false'):
            raise RuntimeError('Unexpected KDE screen lock state: ' + output)
        return output == 'b true'


def wake():
    # Turning the display on does not grant access. Howdy/KDE handles authentication.
    try:
        subprocess.run(['/usr/bin/kscreen-doctor','--dpms','on'], timeout=3,
                       stdout=subprocess.DEVNULL, check=True)
        if kde('GetActive'):
            kde('SimulateUserActivity')
    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
        print('Move the mouse to wake the display.', err)


# All brightness control runs as the desktop user, never via a writable sysfs fd.
CONTROL_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def bus(*args):
    cmd = ['/usr/bin/busctl', '--user', '--timeout=2s', *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or 'D-Bus error')
    return p.stdout.strip()


def integer(reply):
    sig, value = reply.split()
    if sig not in ('i', 'u'):
        raise ValueError('Unexpected numeric D-Bus response: ' + reply)
    return int(value)


class Keyboard:
    def call(self, method, *args):
        return bus('call', 'org.kde.Solid.PowerManagement',
                   '/org/kde/Solid/PowerManagement/Actions/KeyboardBrightnessControl',
                   'org.kde.Solid.PowerManagement.Actions.KeyboardBrightnessControl',
                   method, *args)

    def __init__(self):
        self.maximum = integer(self.call('keyboardBrightnessMax'))
        if self.maximum < 2:
            raise RuntimeError('KDE must detect at least two nonzero keyboard backlight levels.')

    def get(self):
        return integer(self.call('keyboardBrightness'))

    def set(self, value):
        self.call('setKeyboardBrightnessSilent', 'i', str(value))


class Screen:
    service = 'org.kde.ScreenBrightness'
    root = '/org/kde/ScreenBrightness'

    def __init__(self):
        names = shlex.split(bus('get-property', self.service, self.root,
                                self.service, 'DisplaysDBusNames'))
        for name in names[2:]:
            self.path = self.root + '/' + name
            if self.prop('IsInternal') == 'b true':
                self.maximum = integer(self.prop('MaxBrightness'))
                if self.maximum > 0:
                    return
        raise RuntimeError('KDE could not find the internal display.')

    def prop(self, key):
        return bus('get-property', self.service, self.path, self.service + '.Display', key)

    def get(self):
        return integer(self.prop('Brightness'))

    def set(self, value):
        bus('call', self.service, self.path, self.service + '.Display',
            'SetBrightness', 'iu', str(value), '1')


def power_off():
    subprocess.run(['/usr/bin/kscreen-doctor', '--dpms', 'off'], timeout=4,
                   stdout=subprocess.DEVNULL, check=True)


class Lighting:
    """Only take ownership of temporary changes. Respect manual brightness edits."""
    def __init__(self):
        self.panel = self.keys = None
        self.original = self.dimmed = self.initial_keys = self.last_keys = None
        self.dim_uncertain = False
        self.candidate = self.mode = None
        self.candidate_since = None
        self.count = 0
        self.off = False
        self.last_check = 0
        self.pending = set()
        self.retry_at = 0
        self.retry_delay = 1
        try:
            self.panel = Screen()
            print(f'Screen brightness {self.panel.get()}/{self.panel.maximum}', flush=True)
        except CONTROL_ERRORS as exc:
            self.panel = None
            print('Screen dimming unavailable:', exc, flush=True)
        try:
            self.keys = Keyboard()
            self.initial_keys = self.keys.get()
            print(f'Keyboard backlight {self.initial_keys}/{self.keys.maximum}', flush=True)
        except CONTROL_ERRORS as exc:
            self.keys = None
            print('Keyboard backlight control unavailable:', exc, flush=True)

    def brightness(self, dim):
        if self.panel is None:
            return
        if dim and self.dim_uncertain:
            # A timed-out D-Bus call may have succeeded. Never dim twice or
            # overwrite a manual adjustment while retrying.
            if self.panel.get() == self.original:
                self.panel.set(self.dimmed)
            self.dim_uncertain = False
        elif dim and self.original is None:
            current = self.panel.get()
            if current <= 1:
                return
            target = max(1, round(current * prefs['dim_percent'] / 100))
            if target == current:
                return
            self.original, self.dimmed = current, target
            self.dim_uncertain = True
            self.panel.set(target)
            self.dim_uncertain = False
        elif not dim and self.original is not None:
            # If the user moved the slider while dimmed, retain the new value.
            if abs(self.panel.get() - self.dimmed) <= max(1, self.panel.maximum // 100):
                self.panel.set(self.original)
            self.original = self.dimmed = None
            self.dim_uncertain = False

    def keyboard(self, mode):
        if self.keys is None:
            return
        limit = self.keys.maximum
        percent = prefs[f'keyboard_{mode}_percent']
        value = (percent * limit + 50) // 100
        if self.keys.get() != value:
            self.last_keys = value
            self.keys.set(value)

    def change(self, mode, now=None):
        if now is None:
            now = time.clock_gettime(time.CLOCK_BOOTTIME)
        if self.mode != mode:
            self.mode = mode
            self.pending = {'screen', 'keyboard'}
            self.retry_delay = 1
        elif not self.pending or now < self.retry_at:
            return
        for key, apply, arg in (('screen', self.brightness, mode != 'near'),
                                ('keyboard', self.keyboard, mode)):
            if key not in self.pending:
                continue
            try:
                apply(arg)
                self.pending.remove(key)
            except CONTROL_ERRORS as exc:
                print(f'{key} lighting error:', exc, flush=True)
        if self.pending:
            self.retry_at = now + self.retry_delay
            self.retry_delay = min(30, self.retry_delay * 2)
            return
        if not self.panel or not self.keys:
            return
        label = {'near': 'NEAR', 'between': 'BETWEEN', 'far': 'FAR'}[mode]
        percent = prefs[f'keyboard_{mode}_percent']
        print(f'{label} · keyboard backlight {percent}%', flush=True)

    def activity(self, now):
        """Cancel pending dimming and undo only our own lighting changes."""
        if self.off:
            return
        self.candidate, self.count = None, 0
        if self.mode != 'near' or self.pending:
            self.change('near', now)
            self.last_check = now
        else:
            self.maintain_keyboard(now)

    def observe(self, label, free, now, still_idle=None):
        if not free and not self.off:
            self.activity(now)
            return
        if label == 'invalid':
            # A missing target is not an arrival. Preserve both the last
            # lighting state and the brightness saved before dimming.
            self.candidate, self.count = None, 0
            return
        if self.candidate != label:
            self.candidate, self.count = label, 0
            self.candidate_since = now
        self.count += 1
        if self.count < 2:
            return
        if label != 'near' and now - self.candidate_since < 5:
            return
        if self.off:
            if label == 'near':
                self.arrive()
            return
        if self.mode != label or self.pending:
            # Drain input that arrived during the sensor/lighting decision.
            if label != 'near' and still_idle is not None and not still_idle():
                self.activity(now)
                return
            self.change(label, now)
            self.last_check = now
        elif label == 'near':
            self.maintain_keyboard(now)

    def maintain_keyboard(self, now):
        if now - self.last_check >= 5:
            self.last_check = now
            try:
                # The firmware may turn the light off even while someone is reading.
                if self.keys and prefs['keyboard_near_percent'] and self.keys.get() == 0:
                    self.keyboard('near')
            except CONTROL_ERRORS as exc:
                print('Keyboard backlight error:', exc, flush=True)

    def dark(self, fd, active):
        # Lighting calls and sensor reads may block. Recheck the session and
        # lock after them, before requesting DPMS off.
        started = time.clock_gettime(time.CLOCK_BOOTTIME)
        if (classify(sample(fd, 3)) != 'far' or not available(active)
                or not kde('GetActive')
                or time.clock_gettime(time.CLOCK_BOOTTIME) - started >= 2):
            return
        try:
            power_off()
            self.off = True
            print('KDE locked the session. Display power-off requested.', flush=True)
        except CONTROL_ERRORS as exc:
            print('KDE locked the session, but the display power-off request failed:', exc, flush=True)

    def arrive(self):
        self.off = False
        wake()
        self.change('near')
        self.candidate, self.count = 'near', 2

    def restore(self):
        try:
            self.brightness(False)
        except CONTROL_ERRORS as exc:
            print('Could not restore screen brightness:', exc, flush=True)
        try:
            if (self.keys and self.last_keys is not None and self.last_keys != self.initial_keys
                    and self.keys.get() == self.last_keys):
                self.keys.set(self.initial_keys)
            self.last_keys = None
        except CONTROL_ERRORS as exc:
            print('Could not restore the keyboard backlight:', exc, flush=True)
        self.mode = self.candidate = None
        self.pending.clear()
        self.count = 0


def monitor(fd, live=False):
    if not BACKGROUND and not sys.stdin.isatty():
        raise RuntimeError('The test requires an interactive terminal.')
    active = session()
    if kde('GetActive') or not available(active):
        raise RuntimeError('Unlock the screen and open the laptop lid.')
    load_config()
    idle = Idle(prefs['idle_delay_seconds'])
    policy = Presence()
    light = Lighting() if live else None
    try:
        if BACKGROUND:
            sample(fd, 3)
            publish('Sensor connected', ready=True)
        if live:
            print('LIVE. Lighting control and KDE locking are active. Press Ctrl+C to stop.', flush=True)
        else:
            print('PREVIEW. Lighting and locking remain unchanged. Press Ctrl+C to stop.')
        print('Sit in front of the laptop until you see READY.', flush=True)
        while True:
            result = monitor_loop(fd, active, idle, policy, light)
            if result != 'enable':
                break
            light = Lighting()
            policy = Presence()
            print('LIVE. Lighting control and locking are active. Press Ctrl+C to stop.', flush=True)
    finally:
        if light is not None:
            if light.off and not BACKGROUND and available(active):
                wake()
            light.restore()
        idle.sock.close()


def monitor_loop(fd, active, idle, policy, light):
    live = light is not None
    own = False
    old = None
    last_log = 0
    while True:
        if not available(active):
            publish('Waiting for an active session')
            if live:
                light.restore()
                light.off = False
            policy, own, old = Presence(), False, None
            time.sleep(2)
            continue
        start = time.clock_gettime(time.CLOCK_BOOTTIME)
        report = sample(fd, 3)
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        if now - start > 2 or (policy.last is not None and now - policy.last > 3):
            policy = Presence()
            if live:
                light.observe('invalid', True, now)
            if now - start > 2:
                print('Discarded a delayed reading.', flush=True)
                continue
        free = idle.check()
        event = policy.update(now, report, free)
        status = (classify(report), free)
        if live and (policy.armed or policy.left or light.off or light.mode is not None):
            # While dark, only a confirmed approach should wake our own lock.
            light.observe(status[0], free or own or light.off, now, None if own else idle.check)
        if status != old or event or now - last_log >= 5:
            state, sensor_event, v1, v2, v3 = report
            duration = int(now - policy.since) if policy.since is not None else 0
            label = {'near':'NEAR', 'far':'FAR', 'between':'BETWEEN', 'invalid':'UNKNOWN'}[status[0]]
            publish(label)
            extra = f' | state={state} event={sensor_event}' if status[0] == 'invalid' else ''
            print(f'ID 3 | v1={v1} v2={v2} v3={v3} | {label} | idle={int(free)} | far={duration}s{extra}', flush=True)
            last_log, old = now, status
        if event == 'ready':
            print('READY. Lighting control is active.' if live else
                  f"READY. Step away for about {prefs['idle_delay_seconds'] + prefs['lock_delay_seconds'] + 5} s, then return.", flush=True)
        elif event == 'warn':
            print('Lock countdown active. Return or move the mouse to cancel.', flush=True)
            if live:
                try:
                    subprocess.run(['/usr/bin/notify-send','-t','4500','Yoga ToF',
                                    'The screen will lock soon. Move the mouse to keep working.'],
                                   timeout=1, check=False)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        elif event == 'depart':
            if not live:
                print('PREVIEW. The screen would lock now. Return to the laptop.', flush=True)
            elif not kde('GetActive') and available(active) and idle.check():
                final = sample(fd, 3)
                if (classify(final) == 'far' and idle.check() and available(active)
                        and time.clock_gettime(time.CLOCK_BOOTTIME) - now < 2):
                    kde('Lock')
                    for _ in range(10):
                        if kde('GetActive'):
                            own = True
                            break
                        time.sleep(.2)
                    if not own:
                        raise RuntimeError('KDE did not confirm the lock. Check the Meta+L shortcut.')
                    print('KDE confirmed the screen lock.', flush=True)
                    # Locking itself can reset the Wayland idle timer.
                    if available(active):
                        light.dark(fd, active)
                else:
                    policy = Presence()
            else:
                policy = Presence()
        elif event == 'return':
            if not live:
                print('WELCOME BACK. The screen would wake now. KDE handles authentication.')
                if input('Enable lighting, locking and display wake until you press Ctrl+C? [y/N] ').strip().lower() in ('y', 'yes'):
                    return 'enable'
                return
            elif own:
                own = False
                if available(active) and light.off:
                    light.arrive()
                elif light.mode != 'near':
                    light.change('near')
        if live and own and not kde('GetActive'):
            own, policy = False, Presence()
            light.off = False
            light.change('near')
        if live and free and not own and not light.off and light.mode is not None:
            # Wake on Wayland activity instead of sleeping through a keypress.
            if not idle.check(timeout=1) and available(active):
                light.activity(time.clock_gettime(time.CLOCK_BOOTTIME))
        else:
            time.sleep(1)


# KDE session integration. The installer runs as the normal user. Only a
# device-specific udev rule and its reload/removal use sudo.
UNIT = 'yoga-tof.service'
TRAY = 'yoga-tof-tray.service'
MARK = '# Managed by Yoga ToF 14ACN6'
RULE = Path('/etc/udev/rules.d/79-yoga-tof-' + str(os.getuid()) + '.rules')
APP = Path.home() / '.local/lib/yoga-tof/yoga-tof.py'
UNITS = Path.home() / '.config/systemd/user'
SCRIPT = Path(__file__).resolve() if '__file__' in globals() else None
BACKGROUND = False
LAST_STATUS = None


def rule_text():
    return (MARK + '\n' +
            'ACTION=="add|change", SUBSYSTEM=="hidraw", KERNEL=="hidraw*", '
            'SUBSYSTEMS=="hid", KERNELS=="0018:17EF:F006.*", DRIVERS=="hid-sensor-hub", '
            f'RUN+="/usr/bin/setfacl -m u:{os.getuid()}:r-- $devnode"\n')


def unit_text(tray=False):
    mode = '--tray' if tray else '--service'
    options = '-I' if tray else '-I -S'
    desc = 'Yoga ToF KDE indicator' if tray else 'Yoga ToF presence and lighting'
    after = 'plasma-plasmashell.service' if tray else 'plasma-powerdevil.service'
    notify = 'Type=notify\nNotifyAccess=main\nTimeoutStartSec=25\n'
    return f"""{MARK}
[Unit]
Description={desc}
PartOf=graphical-session.target
After={after}
StartLimitIntervalSec=0

[Service]
{notify}ExecStart=/usr/bin/python3 {options} %h/.local/lib/yoga-tof/yoga-tof.py {mode}
Restart=on-failure
RestartSec=8
TimeoutStopSec=15
NoNewPrivileges=yes
UMask=0077
StandardOutput=null
StandardError=journal

[Install]
WantedBy=graphical-session.target
"""


def publish(value, ready=False):
    # Current state in memory only. Do not retain presence history in the journal.
    global LAST_STATUS
    address = os.environ.get('NOTIFY_SOCKET')
    if not BACKGROUND or not address or (value == LAST_STATUS and not ready):
        return
    if address.startswith('@'):
        address = chr(0) + address[1:]
    msg = ('READY=1\n' if ready else '') + 'STATUS=' + value
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1)
        sock.sendto(msg.encode(), address)
    LAST_STATUS = value


def ctl(*args, check=True):
    p = subprocess.run(['/usr/bin/systemctl', '--user', '--no-pager', *args],
                       text=True, capture_output=True, timeout=3 if args[0] == 'show' else 40)
    if p.returncode and check:
        raise RuntimeError(p.stderr.strip() or p.stdout.strip() or 'systemctl failed')
    return p


def properties(unit):
    result = ctl('show', '-p', 'ActiveState', '-p', 'UnitFileState', '-p', 'StatusText',
                 '-p', 'SubState', '-p', 'LoadState', unit, check=False)
    if result.returncode == 4 and not result.stdout:
        return {'LoadState':'not-found', 'ActiveState':'inactive'}
    if result.returncode and 'LoadState=not-found' not in result.stdout:
        raise RuntimeError(result.stderr.strip() or 'Could not reach systemd.')
    return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)


def short_status(info):
    active = info.get('ActiveState')
    if active == 'active':
        return 'Running · ' + (info.get('StatusText') or 'waiting')
    if active == 'activating':
        return 'Connecting to the sensor…'
    if active == 'inactive':
        return 'Paused'
    return 'Status · ' + str(active)


def show_status():
    for name in (UNIT, TRAY):
        info = properties(name)
        print(name, info.get('ActiveState'), info.get('UnitFileState'), info.get('StatusText', ''))
    try:
        path, _ = find_device()
        print('ITE5000', path.name, 'read access granted' if os.access('/dev/'+path.name, os.R_OK)
              else 'no read access')
    except CONTROL_ERRORS as exc:
        print(exc)


def admin(*args, data=None):
    cmd = ['/usr/bin/sudo', '-n', *args]
    p = subprocess.run(cmd, input=data, text=True, capture_output=True, timeout=30)
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or 'Could not change sensor access.')


def require_admin():
    print('A one-time sudo check is required to grant read access to the ITE5000.', flush=True)
    subprocess.run(['/usr/bin/sudo', '-v'], check=True)


def owned_rule():
    if RULE.is_symlink() or (RULE.exists() and RULE.read_text() != rule_text()):
        raise RuntimeError(f'A different rule already exists at {RULE}.')
    return RULE.exists()


def revoke_rule():
    if not owned_rule():
        return
    admin('/usr/bin/rm', '--', str(RULE))
    admin('/usr/bin/udevadm', 'control', '--reload')
    try:
        path, _ = find_device()
    except (RuntimeError, OSError):
        return  # disappeared device also lost its temporary ACL
    node = '/dev/' + path.name
    if os.access(node, os.R_OK):
        admin('/usr/bin/setfacl', '-x', 'u:' + str(os.getuid()), node)


def sensor_check(node, path, desc):
    sensor = os.open(node, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        verify(sensor, path, desc)
        try:
            fcntl.flock(sensor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Sensor busy. Pause Yoga ToF or press Ctrl+C in the other --live or --watch session.')
        sample(sensor, 3)
    finally:
        os.close(sensor)


def install_access(path, desc):
    node = '/dev/' + path.name
    existed = owned_rule()
    if not os.access(node, os.R_OK):
        if not existed:
            acl = subprocess.run(['/usr/bin/getfacl', '-cpn', node], text=True,
                                 capture_output=True, check=True).stdout
            if any(row.startswith(f'user:{os.getuid()}:') for row in acl.splitlines()):
                raise RuntimeError('An access rule already exists for this account. No changes were made.')
        require_admin()
        try:
            if not existed:
                admin('/usr/bin/tee', str(RULE), data=rule_text())
            admin('/usr/bin/udevadm', 'control', '--reload')
            admin('/usr/bin/udevadm', 'trigger', '--action=change', '--settle', str(path))
            sensor_check(node, path, desc)
        except BaseException:
            if not existed and owned_rule():
                revoke_rule()
            raise
        return not existed
    sensor_check(node, path, desc)
    return False


def managed_files():
    return {APP: SCRIPT.read_bytes(), UNITS / UNIT: unit_text().encode(),
            UNITS / TRAY: unit_text(True).encode()}


def previous_files(paths):
    old = {}
    for p in paths:
        if p.is_symlink():
            raise RuntimeError(f'Found an unmanaged symbolic link at {p}.')
        old[p] = p.read_bytes() if p.exists() else None
        if old[p] is not None and MARK.encode() not in old[p].splitlines()[:3]:
            raise RuntimeError(f'Yoga ToF does not manage {p}.')
    return old


def put_files(files):
    import tempfile
    for p, data in files.items():
        if data is None:
            p.unlink(missing_ok=True)
            continue
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as t:
            tmp = Path(t.name)
            t.write(data)
        try:
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)


def tray_imports():
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('AppIndicator3', '0.1')
    from gi.repository import AppIndicator3, GLib, Gtk
    return AppIndicator3, GLib, Gtk


def install():
    if not sys.stdin.isatty():
        raise RuntimeError('Run the installer in a KDE terminal.')
    active = session()
    if not available(active) or kde('GetActive'):
        raise RuntimeError('Unlock the KDE session before installing.')
    ctl('is-active', 'graphical-session.target')
    path, desc = find_device()
    ensure_config()
    files = managed_files()
    previous = previous_files(files)
    # The indicator loads the distro GTK bindings, unlike the isolated sensor worker.
    subprocess.run(['/usr/bin/python3', '-I', str(SCRIPT), '--tray-check'], check=True, timeout=15)
    before = {name: properties(name) for name in (UNIT, TRAY)}
    for name in before:
        if before[name].get('LoadState') not in ('not-found', None) and not previous[UNITS / name]:
            raise RuntimeError('A different service already uses this name: ' + name)
    created = changed = False
    try:
        if before[UNIT].get('ActiveState') in ('active', 'activating'):
            ctl('stop', UNIT)
        created = install_access(path, desc)
        changed = True
        put_files(files)
        subprocess.run(['/usr/bin/systemd-analyze', '--user', '--recursive-errors=no',
                        '--generators=no', 'verify', str(UNITS / UNIT),
                        str(UNITS / TRAY)], check=True, timeout=20)
        ctl('daemon-reload')
        # Upgrading must not undo Pause, Exit or disabled login startup.
        for name, info in before.items():
            fresh = previous[UNITS / name] is None
            if fresh:
                ctl('enable', name)
            if fresh or info.get('ActiveState') in ('active', 'activating', 'failed'):
                ctl('restart', name)
                ctl('is-active', name)
        show_status()
    except BaseException:
        if changed:
            for name in before:
                ctl('stop', name, check=False)
                if previous[UNITS / name] is None:
                    ctl('disable', name, check=False)
            put_files(previous)
            ctl('daemon-reload', check=False)
        if created:
            revoke_rule()
        for name in before:
            if before[name].get('ActiveState') in ('active', 'activating'):
                ctl('start', '--no-block', name, check=False)
        raise
    print('Settings:', CONFIG)
    print('Installed. Existing pause and startup preferences were preserved.')


def uninstall():
    previous = previous_files(managed_files())
    rule = owned_rule()
    if rule:
        require_admin()
    for name in (TRAY, UNIT):
        if previous[UNITS / name] is not None:
            ctl('disable', '--now', name)
    if rule:
        revoke_rule()
    put_files({p:None for p,v in previous.items() if v is not None})
    ctl('daemon-reload')
    print('Yoga ToF removed. Your settings, source file and Howdy configuration are unchanged.')


# The same silhouette remains recognizable at 16–24px in light and dark panels.
TRAY_STYLES = {
    'near': ('#f4f4f5', '#41454b'),
    'between': ('#a1a1aa', '#565b62'),
    'far': ('#343840', '#888e97'),
    'unknown': ('none', '#9ca3af'),
    'paused': ('none', '#747b85'),
}


def tray_state(info):
    active = info.get('ActiveState')
    if active == 'inactive':
        return 'paused'
    if active == 'active':
        return {'NEAR': 'near', 'BETWEEN': 'between', 'FAR': 'far'}.get(
            info.get('StatusText', '').strip().upper(), 'unknown')
    return 'unknown'


def write_tray_icons(directory):
    icons = {}
    for state, (fill, stroke) in TRAY_STYLES.items():
        path = directory / f'yoga-tof-{state}.svg'
        path.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24">'
            f'<g fill="{fill}" stroke="{stroke}" stroke-width="1.25" stroke-linejoin="round">'
            '<circle cx="12" cy="6.1" r="3.7"/>'
            '<path d="M4.6 20.5v-2.7a7.4 7.4 0 0 1 14.8 0v2.7z"/>'
            '</g></svg>\n', encoding='utf-8')
        icons[state] = str(path)
    return icons


PREF_LABELS = {
    'near_raw': ('Near threshold', 'Raw sensor value'),
    'far_raw': ('Far threshold', 'Raw sensor value'),
    'lock_delay_seconds': ('Lock delay', 'seconds'),
    'idle_delay_seconds': ('Wait after activity', 'seconds'),
    'dim_percent': ('Keep screen brightness', '% of current brightness'),
    'keyboard_near_percent': ('Keyboard · near', '%'),
    'keyboard_between_percent': ('Keyboard · intermediate', '%'),
    'keyboard_far_percent': ('Keyboard · away', '%'),
}


def preferences_bytes(values):
    data = {section: {key: values[key] for key in fields} for section, fields in SCHEMA.items()}
    checked = settings(data)
    lines = ['# Yoga ToF preferences', '# Raw thresholds are sensor readings, not verified distances.']
    for section, fields in SCHEMA.items():
        lines.append('')
        lines.append(f'[{section}]')
        lines.extend(f'{key} = {checked[key]}' for key in fields)
    return ('\n'.join(lines) + '\n').encode('utf-8')


def config_snapshot():
    if CONFIG.is_symlink():
        raise RuntimeError('The configuration is a symbolic link. Edit the target file manually.')
    return CONFIG.read_bytes() if CONFIG.exists() else None


def apply_preferences(values, original):
    """Validate first, restart detection only when active, and roll back on failure."""
    new = preferences_bytes(values)
    if config_snapshot() != original:
        raise RuntimeError('The configuration changed externally. Close and reopen Settings.')
    if new == original:
        return
    active = properties(UNIT).get('ActiveState') in ('active', 'activating')
    if config_snapshot() != original:
        raise RuntimeError('The configuration changed externally. Close and reopen Settings.')
    put_files({CONFIG: new})
    if active:
        try:
            ctl('restart', UNIT)
        except CONTROL_ERRORS as exc:
            if config_snapshot() != new:
                raise RuntimeError('Restart failed and another process changed the settings. '
                                   'Check the configuration and service status.') from exc
            put_files({CONFIG: original})
            try:
                ctl('restart', UNIT)
            except CONTROL_ERRORS as recovery:
                raise RuntimeError(f'Settings restored, but the service could not restart: {recovery}') from exc
            raise RuntimeError(f'Could not apply settings. Previous settings restored: {exc}') from exc


def tray_error(Gtk, message, parent=None):
    dialog = Gtk.MessageDialog(
        transient_for=parent, modal=True, message_type=Gtk.MessageType.ERROR,
        buttons=Gtk.ButtonsType.CLOSE, text='Yoga ToF')
    dialog.format_secondary_text(str(message))
    dialog.run()
    dialog.destroy()


def preferences_dialog(Gtk):
    original = config_snapshot()
    values = settings(tomllib.loads(original.decode('utf-8'))) if original is not None else settings({})
    dialog = Gtk.Dialog(title='Yoga ToF Settings', modal=True)
    dialog.set_default_size(445, -1)
    dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    dialog.add_button('Save & Apply', Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    area = dialog.get_content_area()
    grid = Gtk.Grid(column_spacing=16, row_spacing=10, margin=18)
    area.pack_start(grid, True, True, 0)
    row = 0
    controls = {}
    for section, fields in SCHEMA.items():
        header = Gtk.Label(xalign=0)
        header.set_markup('<b>Presence</b>' if section == 'presence' else '<b>Lighting</b>')
        grid.attach(header, 0, row, 3, 1)
        row += 1
        for key, (default, low, high) in fields.items():
            label, unit = PREF_LABELS[key]
            grid.attach(Gtk.Label(label=label, xalign=0, hexpand=True), 0, row, 1, 1)
            spin = Gtk.SpinButton.new_with_range(low, high, 1)
            spin.set_value(values[key])
            spin.set_numeric(True)
            spin.set_digits(0)
            controls[key] = spin
            grid.attach(spin, 1, row, 1, 1)
            grid.attach(Gtk.Label(label=unit, xalign=0), 2, row, 1, 1)
            row += 1
    hint = Gtk.Label(label='Changes are stored locally. Saving restarts detection if it is running.',
                     xalign=0, wrap=True)
    grid.attach(hint, 0, row, 3, 1)
    dialog.show_all()
    try:
        # Keep the dialog open for invalid thresholds without modifying the file.
        while dialog.run() == Gtk.ResponseType.OK:
            try:
                for spin in controls.values():
                    spin.update()
                edited = {key: spin.get_value_as_int() for key, spin in controls.items()}
                if edited != values:
                    apply_preferences(edited, original)
                return
            except CONTROL_ERRORS as exc:
                tray_error(Gtk, exc, dialog)
    finally:
        dialog.destroy()


def tray():
    import tempfile
    Indicator, GLib, Gtk = tray_imports()
    from gi.repository import Gio
    # Private, short-lived paths avoid modifying system icon themes or requiring sudo.
    with tempfile.TemporaryDirectory(prefix='yoga-tof-icons-') as tmp:
        icons = write_tray_icons(Path(tmp))
        return tray_menu(Indicator, GLib, Gtk, tmp, icons, Gio)


def watch_unit(Gio, GLib, refresh):
    """Coalesce systemd change signals and keep a slow fallback status check."""
    service = 'org.freedesktop.systemd1'
    root = '/org/freedesktop/systemd1'
    path = root + '/unit/' + UNIT.replace('-', '_2d').replace('.', '_2e')
    queued = False

    def update():
        nonlocal queued
        queued = False
        refresh()
        return False

    def changed(*_):
        nonlocal queued
        if not queued:
            queued = True
            GLib.timeout_add(200, update)

    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        connection.call_sync(service, root, service + '.Manager', 'Subscribe', None, None,
                             Gio.DBusCallFlags.NONE, 1500, None)
        connection.signal_subscribe(service, 'org.freedesktop.DBus.Properties',
                                    'PropertiesChanged', path, None,
                                    Gio.DBusSignalFlags.NONE, changed)
        return connection
    except GLib.Error:
        return None


def tray_menu(Indicator, GLib, Gtk, icon_dir, icons, Gio=None):
    app = Indicator.Indicator.new('yoga-tof', icons['unknown'],
                                   Indicator.IndicatorCategory.HARDWARE)
    app.set_icon_theme_path(icon_dir)
    app.set_title('Yoga ToF')
    menu = Gtk.Menu()
    def entry(text, callback=None):
        item = Gtk.MenuItem.new_with_label(text)
        if callback is None:
            item.set_sensitive(False)
        else:
            item.connect('activate', callback)
        menu.append(item)
        return item

    title = entry('Yoga ToF')
    menu.append(Gtk.SeparatorMenuItem())
    state = {}
    last_icon = None
    editing = False

    def refresh():
        nonlocal last_icon
        try:
            state.clear()
            state.update(properties(UNIT))
            enabled = state.get('UnitFileState') == 'enabled'
            running = state.get('ActiveState') in ('active', 'activating')
            title.set_label('Yoga ToF · ' + short_status(state))
            toggle.set_label('Pause' if running else 'Resume')
            auto.set_label('Disable startup at login' if enabled else 'Enable startup at login')
            icon = tray_state(state)
        except CONTROL_ERRORS:
            title.set_label('Yoga ToF · Status unavailable')
            icon = 'unknown'
        if icon != last_icon:
            app.set_icon_full(icons[icon], 'Yoga ToF · ' + icon.title())
            last_icon = icon
        return True

    def change(action):
        if editing:
            return
        try:
            refresh()
            if not state:
                raise RuntimeError('Cannot read the service state. Try again in a moment.')
            if action == 'auto':
                cmd = 'disable' if state.get('UnitFileState') == 'enabled' else 'enable'
                ctl(cmd, UNIT)
            else:
                if action == 'toggle':
                    action = 'stop' if state.get('ActiveState') in ('active','activating') else 'start'
                ctl(action, '--no-block', UNIT)
            GLib.timeout_add(800, lambda: (refresh(), False)[1])
        except CONTROL_ERRORS as exc:
            tray_error(Gtk, exc)

    def open_settings(*_):
        nonlocal editing
        if editing:
            return
        editing = True
        try:
            preferences_dialog(Gtk)
            refresh()
        except CONTROL_ERRORS as exc:
            tray_error(Gtk, exc)
        finally:
            editing = False

    def exit_app(*_):
        if editing:
            return
        try:
            # Stop the worker first, allowing it to restore temporary brightness.
            ctl('stop', UNIT)
            if properties(UNIT).get('ActiveState') not in ('inactive', 'failed'):
                raise RuntimeError('Presence detection has not stopped.')
            # A normal exit does not trigger Restart=on-failure.
            Gtk.main_quit()
        except CONTROL_ERRORS as exc:
            tray_error(Gtk, exc)

    entry('Settings…', open_settings)
    toggle = entry('Pause', lambda *_: change('toggle'))
    entry('Restart', lambda *_: change('restart'))
    auto = entry('Start at login', lambda *_: change('auto'))
    menu.append(Gtk.SeparatorMenuItem())
    entry('Exit', exit_app)
    menu.show_all()
    app.set_menu(menu)
    # Keep a reference to the shared bus connection throughout Gtk.main().
    connection = watch_unit(Gio, GLib, refresh) if Gio is not None else None
    refresh()
    app.set_status(Indicator.IndicatorStatus.ACTIVE)
    GLib.timeout_add_seconds(30 if connection is not None else 2, refresh)
    publish('Tray indicator running', ready=True)
    Gtk.main()


def main():
    global BACKGROUND, CONFIG
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true', help='Check sensor compatibility via sysfs without opening the device.')
    parser.add_argument('--watch',action='store_true',help='Preview sensor readings before enabling live actions.')
    parser.add_argument('--live', action='store_true', help='Enable lighting and KDE locking immediately.')
    for option, help_text in (
            ('install', 'Install the KDE user services and tray indicator.'),
            ('uninstall', 'Remove the services and the sensor access rule.'),
            ('status', 'Show service status and sensor access.'),
            ('pause', 'Pause detection until the next login or --resume.'),
            ('resume', 'Resume presence detection and show the tray indicator.'),
            ('service', argparse.SUPPRESS), ('tray', argparse.SUPPRESS),
            ('tray-check', argparse.SUPPRESS)):
        parser.add_argument('--' + option, action='store_true', help=help_text)
    parser.add_argument('--check-config', nargs='?', const='', metavar='FILE',
                        help='Validate a TOML file or the installed preferences.')
    args = parser.parse_args()
    if args.check_config is not None:
        if any(value for key, value in vars(args).items() if key != 'check_config'):
            parser.error('Use --check-config on its own.')
        path = Path(args.check_config).expanduser() if args.check_config else CONFIG
        values = read_config(path)
        print(f'OK · {path}')
        for key, value in values.items():
            print(f'{key} = {value}')
        return
    del args.check_config
    if sum(vars(args).values()) > 1:
        parser.error('Choose one mode at a time.')
    if any((args.install, args.uninstall, args.status, args.pause, args.resume,
            args.service, args.tray, args.tray_check)) and os.geteuid() == 0:
        parser.error('Run this command without sudo.')
    if args.install:
        return install()
    if args.uninstall:
        return uninstall()
    if args.status:
        return show_status()
    if args.pause or args.resume:
        ctl('stop' if args.pause else 'start', UNIT)
        if args.resume:
            ctl('start', TRAY)
        return show_status()
    if args.tray_check:
        tray_imports()
        return
    if args.tray:
        BACKGROUND = True
        return tray()
    BACKGROUND = args.service
    path, desc = find_device()
    node = '/dev/' + path.name
    print(f'ITE5000 I²C 17EF:F006 | {node} | {len(desc)} B | ID 3, 4, 5, 6')
    if args.check:
        return
    fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        # Keep the read-only fd and give up sudo privileges before the test.
        if os.geteuid() == 0:
            uid, gid = int(os.environ.get('SUDO_UID', 0)), int(os.environ.get('SUDO_GID', 0))
            if uid <= 0 or gid <= 0:
                raise RuntimeError('Run this test with sudo from a regular user account.')
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            CONFIG = Path(pwd.getpwuid(uid).pw_dir) / '.config/yoga-tof/config.toml'
        verify(fd, path, desc)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Sensor busy. Pause Yoga ToF or close the other sensor test.')
        if args.watch or args.live or BACKGROUND:
            def stop(*_):
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGHUP, stop)
            return monitor(fd, args.live or BACKGROUND)
        describe(fd)
        if sys.stdin.isatty() and input('Start the 60-second sensor test? [y/N] ').strip().lower() in ('y', 'yes'):
            compare(fd)
    finally:
        os.close(fd)


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('Stopped.')
    except (OSError, RuntimeError, ValueError, ImportError, subprocess.SubprocessError) as exc:
        sys.exit(f'Error: {exc}')
