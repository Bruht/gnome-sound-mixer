# GNOME Sound Mixer

A native GTK4 / libadwaita vertical sound mixer overlay for PipeWire on GNOME.

![GNOME Sound Mixer](docs/preview.png)

## What it does

- **Single-window vertical console** split left to right into **Apps**, **Inputs**, and **Output**
- **Stable rolling 5-app memory**: keeps at least the last 5 apps in fixed columns across pauses/restarts (replacing only the least-recently-used idle slot in place), with idle faders remaining editable for next playback
- **Live audio waves** hugging both sides of active sliders so you can see where sound is coming from at a glance (runs only while the window is open)
- **Per-strip controls** (`DEFAULT | MONO | MUTE`) beneath every vertical fader
- **Single active microphone** rule: unmuting a mic mutes other mics, muting it mutes all mics, and switching the default mic transfers the active state automatically
- **Normalized names** for running apps and hardware devices (strips `PipeWire ALSA [...]`, `.exe`, and raw ALSA suffixes)
- **Local Cast speaker volume** via mDNS + Cast v2 (zero third-party Python packages), so Wi-Fi speakers fed over AUX can be adjusted alongside PipeWire outputs
- **Config view** (`Mixer | Config` toggle in the top right):
  - **Over-Amplification** toggle (100% / 150%, synced with GNOME desktop sound settings)
  - **Devices** switches to show or hide individual inputs and outputs in the Mixer
  - **Cards** on/off toggles and PipeWire profile selectors
- **Spotlight-style overlay**: stays warm in the background with no tray icon, pre-loads and centers on shortcut press, and hides automatically when it loses focus so it never clutters Alt+Tab

## Requirements

- Linux with PipeWire + `pipewire-pulse` (`pactl`, `parec`)
- Python 3.10+ with PyGObject (`GTK 4` and `libadwaita 1.7+`, `pycairo`)
- Optional: `avahi-browse` (for automatic LAN Cast speaker discovery)

On Fedora Workstation, these are preinstalled or available via:

```bash
sudo dnf install python3-gobject gtk4 libadwaita pipewire-utils pulseaudio-utils avahi-tools
```

## Install

```bash
git clone https://github.com/Bruht/gnome-sound-mixer.git
cd gnome-sound-mixer
./install.sh
```

Then bind a custom GNOME keyboard shortcut (for example `Super+G` in **Settings → Keyboard → Custom Shortcuts**) to:

```bash
~/.local/bin/gnome-mixer --toggle
```

### Command-line flags

- `gnome-mixer --toggle` — show centered if hidden/unfocused, hide if focused
- `gnome-mixer --background` — start hidden in the background (used for login autostart)
- `gnome-mixer --config` — open directly on the Config view
- `gnome-mixer --quit` — stop the background instance

Configuration is saved automatically to `~/.config/gnome-mixer/config.json`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
