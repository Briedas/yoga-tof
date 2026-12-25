# Supported laptops

| Model | Sensor | System | Status |
| --- | --- | --- | --- |
| Lenovo Yoga Slim 7 Carbon 14ACN6 (82L0) | ITE5000:00 · 17EF:F006 · I²C HID | Bazzite 45, KDE Plasma on Wayland, x86-64 | Presence, lighting and locking tested on one laptop |

The hardware test used Linux 7.4 RC3. Other kernels, firmware revisions, laptops and desktop environments are unverified. The program checks the bus, device name, hardware IDs and HID report descriptor. Matching vendor and product IDs alone are insufficient.

## Requirements

- Python 3.11 or newer, systemd user services, udev, `busctl`, `getfacl` and `setfacl`.
- One active local KDE Wayland session with PowerDevil, `kscreen-doctor`, and a lid switch at `/proc/acpi/button/lid/LID0/state`.
- PyGObject, GTK 3 and the AppIndicator3 0.1 typelib for the tray. Desktop warnings use `notify-send` when available.
- A KDE-controllable internal panel and at least two nonzero keyboard backlight levels for both lighting features.

## Check another laptop

Run `python3 -I -S yoga-tof.py --check` without sudo. It reads device metadata only. If the check fails, leave the hardware checks intact and skip installation.

After a successful check and installation, pause the service with `python3 -I -S yoga-tof.py --pause`. Run `python3 -I -S yoga-tof.py --watch` to preview readings. At the `[y/N]` prompt, press Enter to exit the preview. You can also press Ctrl+C. Then run `python3 -I -S yoga-tof.py --resume`.

The sensor reports `NEAR`, `BETWEEN`, `FAR` or `UNKNOWN`. The distance thresholds use the raw `v1` field. On the tested laptop, the app requires `v3 = 0` for every far reading during the lock countdown. An uncertain reading resets the countdown and keeps the previous lighting state until reliable readings or user activity resume. Intermittent readings may delay automatic locking. Keep the KDE lock timeout enabled.

For a compatibility report, share the laptop model, distribution, kernel version, Plasma version and which features worked. Omit serial numbers, usernames and full logs.
