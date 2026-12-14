# Kindle HA E-Ink Dashboard

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2025.9%2B-18BCF2.svg)](https://www.home-assistant.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A local touch dashboard for jailbroken Kindles (FW 5.x) with a matching Home Assistant custom integration.

<p align="center">
  <img src="docs/media/dashboard.jpg" alt="Kindle Paperwhite 2 running the Home Assistant E-Ink dashboard" width="320" />
  <img src="docs/media/demo.gif" alt="Touch interaction demo on Kindle Paperwhite 2" width="320" />
</p>

The Kindle pulls Lovelace views, entity states, and history directly from Home Assistant and renders them as crisp grayscale PNGs via FBInk — no external browser or screenshot server required.

---

## Highlights

- **Native Touch Control:** Swipe or tap to switch views, toggle lights, switches, and scenes, adjust supported entities with vertical drag gestures, and tap charts to cycle `6h` / `24h` / `48h`. Tap the top header bar to hide or show the bottom control bar.
- **Zero-SSH Pairing:** Announces itself over mDNS (`_kindle-ha._tcp.local.`) for automatic discovery in Home Assistant, and lets you push your Home Assistant URL and Long-Lived Access Token straight from the HA UI.
- **Low-Power Sleep Display Mode:** Switch to a second dashboard using `rtcwake` deep sleep while still pushing battery/signal telemetry on every wakeup and waking instantly via the power button.
- **Custom `$P` Gestures & Sliders:** Train multi-stroke gestures right on the Kindle to trigger Home Assistant events/services, refresh data, or enter sleep mode.
- **Full Home Assistant Integration:** Exposes battery/system telemetry, frontlight brightness, view/dashboard switching, charger triggers, 3x3 pattern lock, and one-click LAN app updates.
- **Bilingual UI:** Built-in English (`en`) and German (`de`) support on both the Kindle and Home Assistant.

## Table of Contents

- [Requirements](#requirements)
- [Quick Start](#quick-start)
  - [1. Install on the Kindle](#1-install-on-the-kindle)
  - [2. Install the Home Assistant Integration](#2-install-the-home-assistant-integration)
  - [3. Connect & Push Home Assistant Credentials](#3-connect--push-home-assistant-credentials)
  - [4. Choose or Create a Dashboard](#4-choose-or-create-a-dashboard)
- [Home Assistant Entities & Actions](#home-assistant-entities--actions)
- [Features in Detail](#features-in-detail)
  - [Sleep Display Mode (2nd Dashboard)](#sleep-display-mode-2nd-dashboard)
  - [Gestures & Continuous Controls](#gestures--continuous-controls)
  - [3x3 Pattern Lock](#3x3-pattern-lock)
  - [In-App Menu, Language & IP Access Control](#in-app-menu-language--ip-access-control)
  - [Remote App Updates from Home Assistant](#remote-app-updates-from-home-assistant)
- [Device Compatibility & Overrides](#device-compatibility--overrides)
- [Security Notes](#security-notes)
- [Repository Layout, Tests & Logs](#repository-layout-tests--logs)
- [License](#license)

---

## Requirements

### Kindle (Firmware 5.x)

- **Jailbreak, Hotfix, KUAL, and MRPI:** Follow the model-specific guides on the [Kindle Modding Wiki](https://kindlemodding.org/). Place `.bin` packages in `/mnt/us/mrpackages` and install them by typing `;log mrpi` in the Kindle search bar.
- **NiLuJe Python 3 & USBNetwork:** Download both from the [Snapshots of NiLuJe's hacks](https://www.mobileread.com/forums/showthread.php?t=225030) thread on MobileRead:
  - Python 3 (`/mnt/us/python3`) provides `Pillow`, `requests`, `certifi`, and `libevdev`.
  - USBNetwork provides `fbink` (with `Image=Yes`) and optional SSH access. Verify image support on the Kindle with `fbink -v`.
- For device-specific troubleshooting or standalone FBInk builds, see the [MobileRead Kindle Developer's Corner](https://www.mobileread.com/forums/forumdisplay.php?f=150) and [NiLuJe/FBInk](https://github.com/NiLuJe/FBInk).

### Home Assistant (2025.9 or newer)

- A **Long-Lived Access Token** (`Profile -> Security -> Long-Lived Access Tokens`), ideally created for a dedicated non-admin user.
- Any Lovelace dashboard (the default `Overview` dashboard works, or create a dedicated `kindle-dashboard`).
- Optionally [HACS](https://hacs.xyz/) for UI-based installation and updates.

---

## Quick Start

### 1. Install on the Kindle

`extensions/ha_dashboard/config.sh` ships without credentials. For repeat SSH deployments, copy `.env.example` to `.env` (git-ignored) and fill in your hosts and tokens, or pass flags directly on the CLI.

#### Option A: Over USB (No SSH Required)

Connect the Kindle in USB Mass Storage mode and run the installer for your OS:

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\install_usb.ps1 -EnableAutostartFlag
```

```bash
# Linux / macOS
./scripts/install_usb.sh --enable-autostart-flag
```

The Kindle drive/mount point is detected automatically (override with `-KindleDrive E:` or `--mount /path` if needed). Eject safely and launch **KUAL -> HA Dashboard**.

#### Option B: Over SSH

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\install_ssh.ps1 -KindleHost 192.168.1.50 -EnvFile .\.env -InstallUpstart -RestartTouch
```

```bash
# Linux / macOS
./scripts/install_ssh.sh --host 192.168.1.50 --env-file ./.env --install-upstart --restart-touch
```

> **Updating an existing setup:** Pass `-KeepConfig` (PowerShell) or `--keep-config` (Bash) to preserve your on-device `config.sh`.

#### Enabling Boot Autostart Later

If you installed over USB, you can install the Upstart boot service directly on the Kindle via **`Menu -> Options -> Install Boot Service`** (runs `install_autostart.sh install` and immediately remounts `/` read-only), or remotely via SSH:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -KindleHost 192.168.1.50 -Action install
```

```bash
./scripts/install_autostart.sh --host 192.168.1.50 --action install
```

---

### 2. Install the Home Assistant Integration

#### Via HACS (Recommended)

1. Open **HACS** in Home Assistant and search for **Kindle HA E-Ink Dashboard**.
   - If it is not listed in the default store yet, open **HACS -> Custom repositories**, add `https://github.com/Fips11/kindle-ha-dashboard` as category **Integration**, and search again.
2. Download the integration and restart Home Assistant.

#### Via SSH (Manual Deploy)

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\deploy_ha_component.ps1 -HaHost homeassistant.local -User root
```

```bash
# Linux / macOS
./scripts/deploy_ha_component.sh --host homeassistant.local --user root
```

---

### 3. Connect & Push Home Assistant Credentials

1. Launch **KUAL -> HA Dashboard** on the Kindle.
2. In Home Assistant, open **Settings -> Devices & services**:
   - **Same subnet:** The Kindle appears automatically under **Discovered** via mDNS (`_kindle-ha._tcp.local.`). Click **Configure**.
   - **Manual / cross-VLAN / VPN:** Click **+ Add integration -> Kindle HA E-Ink Dashboard** and select a discovered Kindle or enter its IP address manually (default port `8099`).
   - Leave `API Token (optional)` empty unless you explicitly configured `API_TOKEN` in `config.sh`.
3. Push a Home Assistant access token to the Kindle (no SSH needed):
   - Create a **Long-Lived Access Token** under **Profile -> Security -> Long-Lived Access Tokens** (ideally for a dedicated non-admin user).
   - Open **Settings -> Devices & services -> Kindle HA E-Ink Dashboard -> Configure**.
   - Confirm the prefilled **Home Assistant URL** (auto-detected LAN IPv4 address, since Kindle BusyBox cannot resolve `.local` hostnames), paste the token, select your dashboard, and keep **Activate immediately on Kindle** enabled.

The token is written directly to `/mnt/us/extensions/ha_dashboard/ha_profiles.json` on the Kindle and is **never** saved in Home Assistant options or logged in the HA recorder/history. You can also push profiles from automations via `kindle_ha_dashboard.push_ha_profile` or over SSH:

```bash
ssh -p 22 root@192.168.1.50 "/mnt/us/extensions/ha_dashboard/bin/dashboard.sh add_ha [http://192.168.1.60:8123](http://192.168.1.60:8123) YOUR_LONG_LIVED_TOKEN kindle-dashboard"
```

---

### 4. Choose or Create a Dashboard

Switch dashboards at any time using the **Dashboard** dropdown entity in Home Assistant (including the built-in `Overview` dashboard). For the cleanest E-Ink layout, create a dedicated dashboard:

1. Open **Settings -> Dashboards -> + Add Dashboard -> New dashboard from scratch**.
2. Set a title (e.g. `Kindle`) and URL path `kindle-dashboard`, then click **Create**.
3. Edit the dashboard — every view tab (`+`) becomes a swipeable page and top tab on the Kindle.
4. Add supported cards: `tile`, `button`, `light`, `entity`, `gauge`, `entities`, `glance`, `heading`, `history-graph`, `statistics-graph`, and `sensor` (`graph: line`). Aim for **4–8 tiles** or **1–2 charts** per view so content fits cleanly without scrolling.
5. Select the dashboard in Home Assistant (or tap **Refresh** on the Kindle) to apply immediately.

---

## Home Assistant Entities & Actions

Once paired, the integration registers one Home Assistant device with the following entities:

| Category | Entities |
| :--- | :--- |
| **Controls** | `View` (select), `Dashboard` (select), `Frontlight` (light), `Frontlight brightness` (number, `0–24`), `Sleep display mode` (switch), `Sleep display dashboard` (select), `Refresh now` (button), `Lock now` (button), `Gesture` (event: `gesture` / `slider`) |
| **Telemetry & Diagnostics** | `Battery` (`%`), `Battery voltage` (`mV`), `Battery current` (`mA`), `Battery capacity` (`mAh`), `Battery temperature` (`°C`), `Battery charge cycles`, `Charging` (binary), `Wi-Fi signal`, `Free storage` (`MB`), `Memory usage` (`%`), `System uptime`, `Active view`, `Operating mode` (`interactive` / `sleep` / `offline`), `Last sync`, `Last seen`, `IP address`, `Dashboard active` (binary), `Cover` (binary, Hall sensor), `Pattern lock` (binary) |
| **Configuration & Updates** | `Refresh interval` (`30–3600 s`), `Sleep display interval` (`60–86400 s`), `Display language` (`en` / `de`), `Lock mode` (`off` / `control` / `full`), `Lock timeout` (`15–600 s`), `When charging starts`, `When charging ends`, `Autostart` (switch), `Full E-Ink refresh` (button), `Restart` (button), `Kindle app` (update) |

### Admin Actions (Services)

| Action | Purpose |
| :--- | :--- |
| `kindle_ha_dashboard.push_ha_profile` | Push a Home Assistant URL, token, and dashboard path directly to `ha_profiles.json`. |
| `kindle_ha_dashboard.upsert_gesture` | Create or update a `$P` gesture template or continuous slider. |
| `kindle_ha_dashboard.delete_gesture` | Delete a gesture template or slider by ID. |
| `kindle_ha_dashboard.import_gestures` | Replace the Kindle's `gestures.json` store from JSON. |
| `kindle_ha_dashboard.export_gestures` | Return the Kindle's current `gestures.json` store. |

### Hardware Telemetry Notes

- Reported sensors reflect actual hardware readings (`gasgauge-info`, `sysfs`, `/proc`, and Hall sensor); metrics unsupported by a given Kindle model report `unknown` rather than fabricated values.
- Magnetic cover changes are pushed immediately as `kindle_ha_dashboard_cover` events in addition to regular status polls.
- Ambient light, extra SoC temperature sensors, warm/amber frontlight channels, and accelerometer/orientation sensors are not currently exposed.

---

## Features in Detail

### Sleep Display Mode (2nd Dashboard)

In interactive mode, the Kindle stays awake via a 60-second `powerd` keepalive for instant touch response and HA control. For ultra-low-power wall displays, enable **Sleep Display Mode**:

- **Configure:** Pick a second dashboard via `Sleep display dashboard` and set `Sleep display interval` (`60–86400 s`) in Home Assistant, or configure `SLEEP_DASHBOARD_PATH`, `SLEEP_INTERVAL_SEC`, `SLEEP_GRACE_SEC` (default `20 s`), `SLEEP_FRONTLIGHT_LEVEL` (default `0`), `SLEEP_MODE` (`rtcwake` or `active`), and `AUTOSTART_MODE="sleep"` in `config.sh`.
- **Activate:** Toggle `Sleep display mode` in Home Assistant, tap `Menu -> Sleep Display (Low Power)` on the Kindle, or run `dashboard.sh sleep_start` over SSH. On initial entry, the Kindle waits `SLEEP_GRACE_SEC` before its first `rtcwake` suspend so you cannot accidentally lock yourself out.
- **Persistent Telemetry & Remote Wakeup:** `Sleep display mode`, `Sleep display dashboard`, and `Sleep display interval` remain editable while the Kindle sleeps. On each scheduled RTC wakeup, the Kindle connects Wi-Fi, pushes current battery/signal stats (`kindle_ha_dashboard_telemetry`, keeping battery sensors visible instead of `unavailable`), checks whether sleep mode was disabled in HA (returning immediately to interactive mode if so), and otherwise refreshes the display and goes straight back to `rtcwake` sleep without waiting the grace period again.
- **Instant Manual Wakeup:** Press the Kindle power button during `rtcwake` sleep to exit Sleep Display mode immediately, return to the interactive dashboard, and sync the HA switch back to `off`.
- **Charger Triggers:** Configure `ON_CHARGE_START` (`wake_interactive`, `sync_only`, `ignore`) and `ON_CHARGE_END` (adds `sleep`) either in Home Assistant or `config.sh`.

### Gestures & Continuous Controls

Open **`Menu -> Options -> Gestures & Sliders`** on the Kindle to record and manage custom multi-stroke `$P` gestures (saved to `/mnt/us/extensions/ha_dashboard/gestures.json` after at least 2 samples). Short taps and horizontal page-turn swipes remain reserved for navigation.

- **Gesture actions:** Emit a `kindle_ha_dashboard_gesture` event, call any Home Assistant service with optional `service_data`, refresh the dashboard, or enter Sleep Display mode.
- **Continuous sliders:** Vertical drags on supported cards adjust `light`, `climate`, `cover`, `fan`, `media_player`, `number`, and `input_number` entities directly and refresh state afterward.
- **Limits:** Up to `32` gesture templates, `16` sliders, `5` samples per template, and `256` points per sample.

### 3x3 Pattern Lock

Optional Android-style 3x3 pattern lock (`LOCK_MODE="off"` by default). Patterns require at least 4 nodes (`1` top-left to `9` bottom-right; unvisited intermediate nodes on a straight line are included automatically) and are stored as salted SHA-256 hashes in `config.sh`.

- **Configure on-device:** `Menu -> Options -> Set Pattern (3x3)` (draw twice to confirm) or `Remove Pattern`.
- **Configure via SSH:**
  ```sh
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_pattern 1-2-3-6-9
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh clear_pattern
  ```
- **Modes (`LOCK_MODE` / HA `Lock mode`):**
  - `off` — No lock (default).
  - `control` — Dashboard stays visible; entity actions, `IPs`, and `Exit` prompt for the pattern and stay unlocked for `LOCK_TIMEOUT_SEC` (`15–600 s`, default `60 s`).
  - `full` — Covers the entire screen with the lock screen after timeout.
- Five consecutive wrong attempts trigger a 30-second lockout.

### In-App Menu, Language & IP Access Control

KUAL shows a single `HA Dashboard` entry; everything else lives inside the bottom bar's **`Menu`** button (the HTTP API on `:8099`, mDNS, and keepalive stay active while menus are open):

- **Main Menu:** Return to dashboard, start `Sleep Display (Low Power)`, run `Update Sleep Display Once`, open `Clients & HA Hosts (IPs)`, open `Options`, or exit back to KUAL.
- **Options:** Toggle display language (`EN`/`DE`), bottom control bar visibility, autostart flag, Upstart boot service, 3x3 pattern lock, lock mode, charger actions, `Remote Update` (`ON`/`OFF`), gestures/sliders, or reboot the Kindle.
- **Language via CLI:**
  ```sh
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_lang de
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_lang en
  ```
- **Clients & HA Hosts (`IPs`):** View every IP that has contacted `:8099` alongside saved Home Assistant profiles:
  - Toggle between `Blacklist` (default; allow all except blocked) and `Allowlist` (approved IPs only; others receive HTTP `403`), and `Block`/`Allow` individual IPs (saved to `IP_FILTER_MODE`, `ALLOWED_IPS`, `BLOCKED_IPS`).
  - Tap **`Use HA`** next to any saved Home Assistant profile to switch `HA_URL`, `HA_TOKEN`, and dashboard path in a single tap.

### Remote App Updates from Home Assistant

Whenever you update the integration (via HACS or SSH), Home Assistant compares the bundled Kindle extension (`kindle_bundle.tar.gz`, built deterministically by `scripts/build_bundle.py` and verified byte-for-byte in CI) against the Kindle's `sw_version` and surfaces a native **`Kindle app`** update entity when a newer release is available:

1. On the Kindle, enable **`Menu -> Options -> Remote Update`** (`ALLOW_REMOTE_UPDATE=1`, off by default).
2. In Home Assistant, click **Install** on the `Kindle app` update entity.
3. Home Assistant pushes the archive over LAN (`POST /api/update`) with its SHA-256 checksum. The Kindle verifies the checksum, runs Python/JSON/shell syntax checks in a staging directory, preserves `config.sh`, `ha_profiles.json`, `gestures.json`, and `autostart`, swaps files atomically (with automatic rollback on failure), and restarts the dashboard.

---

## Device Compatibility & Overrides

Display dimensions, touch input, fonts, and Wi-Fi interface are auto-detected at startup:

- **Display:** Probed via `fbink -e` (falling back to `fb0` or `758x1024`). Layouts, fonts, and swipe thresholds scale proportionally across screens such as `600x800`, `758x1024`, `1072x1448`, and `1264x1680`.
- **Touch:** Handled via `libevdev` on the detected `/dev/input/event*` node with automatic coordinate scaling (`1:1` or normalized ranges such as `0..4095`).
- **Fonts:** Loaded from `extensions/ha_dashboard/fonts/`, KOReader (`/mnt/us/koreader/fonts/noto/`), or stock Kindle fonts (`/usr/java/lib/fonts/`).
- **Power:** Battery metrics read from `gasgauge-info` or `/sys/class/power_supply/`.

If auto-detection needs tuning on a specific model, override `FBINK_BIN`, `TOUCH_DEVICE`, `SCREEN_WIDTH`, `SCREEN_HEIGHT`, or `FRONTLIGHT_MAX` in `config.sh`.

---

## Security Notes

- **Use a dedicated non-admin HA user:** `HA_TOKEN` is stored in plaintext on the Kindle's USB storage (`/mnt/us/extensions/ha_dashboard/config.sh` and `ha_profiles.json`).
- **Keep port `8099` local:** Never expose it to the internet. On shared LANs, set `API_TOKEN` in `config.sh` and enter the same token in the Home Assistant integration (`POST /api/control` and `POST /api/update` enforce it; `GET /api/status` remains open for discovery).
- **Remote updates are opt-in:** `ALLOW_REMOTE_UPDATE=0` by default and can only be enabled directly on the Kindle or via SSH. On shared networks, pair it with `API_TOKEN` or `Allowlist` mode — or disable it again after updating.
- **Sensitive entities:** Avoid placing door locks, alarm panels, or garage doors on dashboards accessible to others unless Pattern Lock is enabled.
- **Harden the Kindle:** Once setup is finished, disable Telnet (`:23`) and passwordless KOReader SSH (`:2222`), keeping key-based SSH only. Note that KUAL extensions under `/mnt/us` execute as `root`, so anyone with physical USB access can modify files there.

---

## Repository Layout, Tests & Logs

```text
├── extensions/ha_dashboard/              # Deployed to /mnt/us/extensions/ha_dashboard/ on the Kindle
├── custom_components/kindle_ha_dashboard/# HACS-compatible Home Assistant custom integration
├── scripts/                              # USB, SSH, autostart, HA deploy (.ps1/.sh) & bundle builder
├── system/upstart/ha-dashboard.conf      # Kindle Upstart autostart service template
├── tests/                                # Offline unit tests & syntax checks
└── .env.example                          # Local host/token template (.env is git-ignored)
```

Run offline unit tests locally:

```powershell
python -m unittest discover -s .\tests -v
```

Run a live self-test on the Kindle (checks HA connectivity, entity states, history, and renders all views to `/tmp`):

```bash
ssh -p 22 root@192.168.1.50 "python3 /mnt/us/extensions/ha_dashboard/bin/touch_dashboard.py --self-test"
```

Runtime logs are written to RAM at `/tmp/ha_dashboard.log` (rotated at 256 KB) to avoid flash wear.

---

## License

Released under the [MIT License](LICENSE).
````[cite: 1]