# VDS Control

A **Decky Loader** plugin for Steam Game Mode (CachyOS / SteamOS / AMD BC-250) that brings full **Sony DualSense** battery monitoring and **[vDS Mango](https://m0n7y5.github.io/vds-mango/)** hardware controls straight into Steam's UI.

## Features

- **Native-style Steam Top Bar Battery Indicator:**
  - Displays a DualSense icon, battery level bar, percentage, and a dynamic 3.5 mm **headset icon** (to the left of the controller icon when plugged in) directly in the Steam Game Mode header, updating in ~1.5–2 s via lightweight push/in-memory telemetry (supports multiple DualSense controllers simultaneously).
  - **Customizable color themes:** *Traffic Light* (green / yellow / red with user-defined `%` thresholds) or *Official Steam* (clean white).
  - **Configurable position:** before the notification bell, before the network icon, or next to the clock.
  - **Low-battery alerts:** Steam toast notification + periodic smooth red breathing glow on the DualSense lightbar (repeats every 60s while `<= threshold` and discharging, running in the background even when Steam is closed during KytyPS5-Native games).
- **Direct `vds-mango` Integration (`/run/vdsd.sock`):**
  - Live tuning of **HD-Haptics strength**, **Rumble strength**, **Audio buffer latency** (`32`–`128`), and **Touchpad click** (`strong` / `medium` / `weak` / `off`).
  - Automatic toast popup when a new Bluetooth DualSense is paired, with 1-click **Attach to vDS Mango**.
  - Guided **Install / Start vDS Mango** setup card when `vdsd` is not yet installed or running.
  - Firmware version display + hardware revision detection (`BDM-010`–`BDM-050` / DualSense Edge) + optional Sony latest firmware check.
- **Live Audio, Microphone, Triggers & Lightbar Controls:**
  - **Controller speaker volume** (`0–150%`) with a PS5-style chime played exclusively through the DualSense PipeWire sink (`pw-play --target <serial>`) using headset-safe speaker routing with `+6 dB` preamp, plus optional **KytyPS5-Native speaker sync** (auto-detected when KytyPS5 is installed, supporting automatic bidirectional background sync even while Steam is closed, auto-registration in `keep-plugins`, or a dedicated `0–200%` KytyPS5 slider).
  - **HD-Haptics audio gain** (`0–100%`), **Microphone mute/unmute**, **Headphone jack (P2) default output toggle**, and optional **Auto-switch on P2 headset plug/unplug** (runs in background via `/run/vdsd.sock`, working even when Steam is closed).
  - **Bidirectional Steam & KytyPS5 Lightbar Sync:** lightbar brightness (`0–100%`) and color presets (*Steam Cyan*, *PS5 Blue*, *Ice White*, *Green*, *Purple*, *Red*, *Custom Steam*, *Off*) stay automatically synchronized with Steam and KytyPS5-Native (`light_brightness` `10–100%`, mtime-gated), with automatic LED restore after KytyPS5 exits or low-battery glow pulses (ignores `"0 0 0"` SDL hidraw state).
  - Built-in hardware tests: **Test Vibration (`buzz`)**, **Test Adaptive Triggers (L2/R2)**, and **Test Lightbar (breathing glow)**.
  - **Built-in 1-Click Auto-Updater:** checks GitHub Releases every 6h (using system CA bundle for Decky v4 SSL compatibility), shows a Steam toast popup when a new version is out, and updates the plugin directly from the panel (or respects `pacman` when installed via `PKGBUILD`).

## Requirements

- **Decky Loader** (v3 / v4)
- **PipeWire** (`pactl`, `pw-play`)
- **[vDS Mango](https://m0n7y5.github.io/vds-mango/)** (`vdsd.service`) for full Bluetooth DualSense USB emulation (speaker, mic, HD-haptics, adaptive triggers). Falls back to `/sys/class/power_supply/ps-controller-battery-*` for basic battery reading.

## Installation

### Option 1 — Decky Loader Install from URL (Recommended)
1. In Steam Game Mode, open **Decky Loader → Settings → Developer → Install Plugin from URL**.
2. Paste the permanent latest-release link:
   ```
   https://github.com/Snk-B/decky-vds-control/releases/latest/download/VDS-Control.zip
   ```
3. Confirm installation — no manual file copy needed!

*(You can also download `VDS-Control.zip` from the [Releases](https://github.com/Snk-B/decky-vds-control/releases/latest) page and use **Install Plugin from ZIP**.)*

### Option 2 — Arch Linux / CachyOS (`pacman` via `Snk-B/bc250-packages` or `PKGBUILD`)
Add the [`Snk-B/bc250-packages`](https://github.com/Snk-B/bc250-packages) repository to `/etc/pacman.conf` (if not already added) and install:
```bash
printf "\n[bc250-cockpit]\nSigLevel = Optional TrustAll\nServer = https://snk-b.github.io/bc250-packages/\$arch\n" | sudo tee -a /etc/pacman.conf
sudo pacman -Sy decky-vds-control
```
Or build locally from source:
```bash
git clone https://github.com/Snk-B/decky-vds-control.git
cd decky-vds-control/packaging
makepkg -si
```

### Option 3 — Manual Install
```bash
git clone https://github.com/Snk-B/decky-vds-control.git
sudo cp -r decky-vds-control ~/homebrew/plugins/VDS-Control
sudo chown -R root:root ~/homebrew/plugins/VDS-Control
sudo systemctl restart plugin_loader.service
```

## Credits

- Built for the **AMD BC-250** & Linux gaming community by **Davidson Braga (`Snk-B`)**.
- Powered by **[vDS Mango](https://m0n7y5.github.io/vds-mango/)** (`m0n7y5`) and **[vDS](https://github.com/hurryman2212/vds)** (`hurryman2212`).

## License

MIT License — see [LICENSE](LICENSE).
