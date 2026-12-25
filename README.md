# Yoga ToF

Automatic screen locking and adaptive lighting for **KDE Plasma on Wayland**. Yoga ToF reads the laptop’s built-in time-of-flight sensor locally, without using the camera.

| When you… | Default behavior |
| --- | --- |
| Sit nearby | Restore screen brightness and light the keyboard |
| Lean back | Reduce screen brightness to 80% of its previous level and halve the keyboard light |
| Walk away | Turn off the keyboard light, then lock KDE and switch off the display after 15 seconds of confirmed absence while idle |
| Return | Wake the display. KDE still handles authentication |

Typing, moving the pointer or other activity reported by KDE keeps the screen and keyboard at their near settings. Yoga ToF receives only the Wayland idle state. It does not read keystrokes or pointer coordinates.

**Wait after activity** (`idle_delay_seconds`) defaults to 10 seconds. After that, dimming requires five seconds of consistent readings. The lock timer runs independently from dimming and starts once idle and away. With the defaults, walking away immediately after typing allows dimming after about 15 seconds and locking after about 25 seconds. Activity cancels both timers and restores lighting. KDE still controls its own power and lock policies.

Tested on the [Lenovo Yoga Slim 7 Carbon 14ACN6](SUPPORTED.md) running Bazzite 45. Keep KDE’s own lock timeout enabled as a fallback.

## Install

Run these commands from the project directory in an unlocked KDE session. Check [requirements](SUPPORTED.md#requirements) first.

```sh
python3 -I -S yoga-tof.py --check
python3 -I -S yoga-tof.py --install
```

Continue only if the check finds a matching sensor. Run as your regular user. The installer may request `sudo` to grant read access to the sensor. It starts two user services and adds a tray indicator.

Run the same installer to upgrade. It preserves your settings, paused state and startup preferences. If you previously used **Exit**, run `python3 -I -S yoga-tof.py --resume` to start both services.

## System tray

The person icon is light when you are near, gray at an intermediate distance, dark when you are away, and outlined when detection is paused or the reading is unknown. If Plasma hides it, set Yoga ToF to **Always shown** under the system tray settings.

Open **Settings** from the tray, adjust thresholds, lock delay or lighting and select **Save & Apply**. Use **Pause** to temporarily stop detection or **Exit** to stop detection and close the indicator until the next login. Disable detection at startup from the menu if you do not want it to start automatically at login. To reopen the indicator and resume detection, run `python3 -I -S yoga-tof.py --resume`.

## Configure

Edit `~/.config/yoga-tof/config.toml`. The installer copies [the defaults](config.toml) once and preserves your edits. Validate the file before restarting the service.

```sh
python3 -I -S yoga-tof.py --check-config && systemctl --user restart yoga-tof.service
```

To remove the services and the sensor rule while keeping your settings, run `python3 -I -S yoga-tof.py --uninstall`.

## License

[MIT](LICENSE)
