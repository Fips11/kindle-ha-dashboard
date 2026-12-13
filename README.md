# Kindle HA E-Ink Dashboard

Touch dashboard for jailbroken Kindles (FW 5.x) with a matching Home Assistant integration.

The Kindle fetches views, entity states, and history data directly from Home Assistant and renders them as grayscale PNGs via FBInk. You can switch pages by swiping or tapping, toggle lights, switches, or scenes right on the screen, tap charts to cycle between `6h`, `24h`, and `48h`, and tap the black top header bar to hide or show the bottom control buttons (freeing extra space for cards). Optionally, the Kindle announces itself over mDNS (`_kindle-ha._tcp.local.`) and exposes battery telemetry, frontlight controls, dashboard/page selection, sleep mode, and restart/configuration entities in Home Assistant.

<p>
  <img src="docs/media/dashboard.jpg" alt="Kindle Paperwhite 2 running the Home Assistant E-Ink dashboard" width="300" />
  <img src="docs/media/demo.gif" alt="Touch interaction demo on Kindle Paperwhite 2" width="300" />
</p>

## Requirements

On the Kindle (FW 5.x):
- Jailbreak, hotfix, KUAL, and MRPI: follow the model and firmware guides in the [Kindle Modding Wiki](https://kindlemodding.org/). Additional `.bin` packages go into `/mnt/us/mrpackages` and are installed via `;log mrpi` in the Kindle search bar.
- NiLuJe Python 3 (`/mnt/us/python3`, provides Pillow, requests, certifi, and libevdev) and USBNetwork (bundles `fbink` with `Image=Yes` and optional SSH access): grab both from the [Snapshots of NiLuJe's hacks](https://www.mobileread.com/forums/showthread.php?t=225030) thread on MobileRead.
- For troubleshooting, device-specific questions, or standalone FBInk builds, check the [MobileRead Kindle Developer's Corner](https://www.mobileread.com/forums/forumdisplay.php?f=150) and [NiLuJe/FBInk](https://github.com/NiLuJe/FBInk). You can check image support on the device with `fbink -v`.

In Home Assistant (2025.9 or newer):
- A Long-Lived Access Token created under `Profile -> Security -> Long-Lived Access Tokens`, ideally for a dedicated non-admin user.
- Any Lovelace dashboard (you can use the default `Overview` dashboard or create a dedicated `kindle-dashboard` under `Settings -> Dashboards`).
- Optionally [HACS](https://hacs.xyz/) if you want to install the custom integration through the Home Assistant UI instead of copying files via SSH.

## Device Compatibility

Resolution, fonts, touch device, and Wi-Fi interface are detected automatically at startup:
- Screen size and device model come from `fbink -e` (falling back to `fb0` or `758x1024`). Layout, fonts, and swipe thresholds scale proportionally for displays like `600x800`, `758x1024`, `1072x1448`, and `1264x1680`.
- Touch events run via `libevdev` on the detected `/dev/input/event*` node with coordinate scaling (whether 1:1 or normalized e.g. `0..4095`).
- Fonts are loaded from `extensions/ha_dashboard/fonts/`, KOReader (`/mnt/us/koreader/fonts/noto/`), or the stock Kindle fonts in `/usr/java/lib/fonts/`.
- Battery stats are read via `gasgauge-info` or `/sys/class/power_supply/`.

If auto-detection needs tuning on a specific model, you can override `FBINK_BIN`, `TOUCH_DEVICE`, `SCREEN_WIDTH`, `SCREEN_HEIGHT`, and `FRONTLIGHT_MAX` in `config.sh`.

## Repository Layout

- `extensions/ha_dashboard/` goes onto the Kindle at `/mnt/us/extensions/ha_dashboard/`
- `custom_components/kindle_ha_dashboard/` is the Home Assistant custom integration (HACS-compatible)
- `scripts/` holds installers for USB, SSH, autostart, and Home Assistant (`.ps1` for Windows and `.sh` for Linux/macOS)
- `system/upstart/ha-dashboard.conf` is the Upstart autostart service template for the Kindle
- `.env.example` provides a template for local hosts and tokens (`.env` is git-ignored)

## Language

The Kindle display defaults to English (`UI_LANG="en"`) and supports switching between English (`en`) and German (`de`) at runtime:

- In Home Assistant via the `Display language` (`Anzeigesprache`) select entity (`en` / `de`).
- Inside the in-app `Menu -> Options -> Language`.
- Over SSH or terminal:

```sh
/mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_lang de
/mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_lang en
```

Home Assistant integration dialogs and entity names follow your Home Assistant profile language (`en` and `de` translations included).

## Kindle Installation

The `config.sh` file in this repository contains no credentials. If you deploy regularly, copy `.env.example` to `.env` and set your host and token there, or pass them directly as CLI parameters.

### Over USB (no SSH required)

Connect the Kindle in USB Mass Storage mode and run the installer for your OS:

Windows:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_usb.ps1 -EnableAutostartFlag
```

Linux / macOS:
```bash
./scripts/install_usb.sh --enable-autostart-flag
```

The Kindle drive or mount point is detected automatically (pass `-KindleDrive E:` or `--mount /path` if needed). Eject the Kindle safely afterward and open KUAL -> `HA Dashboard`.

### Over SSH

Windows:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_ssh.ps1 -KindleHost 192.168.1.50 -EnvFile .\.env -InstallUpstart -RestartTouch
```

Linux / macOS:
```bash
./scripts/install_ssh.sh --host 192.168.1.50 --env-file ./.env --install-upstart --restart-touch
```

When updating an already configured Kindle, pass `-KeepConfig` (PowerShell) or `--keep-config` (Bash) to preserve your existing `config.sh` on the device.

### Setting Up Boot Autostart Later

If you installed over USB, you can enable the Upstart autostart service directly on the device:

Inside the dashboard, open `Menu -> Options -> Install Boot Service` (runs `/mnt/us/extensions/ha_dashboard/bin/install_autostart.sh install` and remounts `/` read-only immediately afterward).

You can also run it remotely via SSH:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -KindleHost 192.168.1.50 -Action install
```

```bash
./scripts/install_autostart.sh --host 192.168.1.50 --action install
```

## Installing & Setting Up in Home Assistant

### 1. Install the Integration

Via HACS:
1. Open `HACS` in Home Assistant and search for `Kindle HA E-Ink Dashboard`.
2. Download the integration and restart Home Assistant.

If it does not appear in the HACS search yet, add it as a custom repository:
1. Open `HACS -> Custom repositories` and add `https://github.com/Fips11/kindle-ha-dashboard` with category `Integration`.
2. Download `Kindle HA E-Ink Dashboard` and restart Home Assistant.

Or copy it directly via SSH:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\deploy_ha_component.ps1 -HaHost homeassistant.local -User root
```
```bash
./scripts/deploy_ha_component.sh --host homeassistant.local --user root
```

### 2. Connect the Kindle

1. Start the app on the Kindle (`KUAL -> HA Dashboard`).
2. In Home Assistant, open `Settings -> Devices & services`:
   - On the same subnet, the Kindle appears automatically under `Discovered` via mDNS (`_kindle-ha._tcp.local.`). Click `Configure` to accept it.
   - You can also click `+ Add integration -> Kindle HA E-Ink Dashboard`. The setup dialog scans mDNS for Kindles on your LAN and lists them for selection, with a manual IP option (`port 8099`) for VPN or cross-VLAN setups.
   - Leave `API Token (optional)` empty unless you explicitly set `API_TOKEN` in `config.sh` on the Kindle.

### 3. Push Home Assistant URL, Token, and Dashboard

Home Assistant can already read telemetry and control the Kindle after step 2. To let the Kindle fetch dashboards and toggle entities from Home Assistant, push a Long-Lived Access Token once (no SSH needed):

1. Create a Long-Lived Access Token in Home Assistant under `Profile -> Security -> Long-Lived Access Tokens` (ideally using a dedicated non-admin user).
2. Open `Settings -> Devices & services -> Kindle HA E-Ink Dashboard` (or click `Kindle HA E-Ink Dashboard >` at the top left of the Kindle device page) and click `Configure`.
3. Verify the prefilled `Home Assistant URL` (the integration auto-detects the LAN IPv4 address because Kindle BusyBox cannot resolve `.local` names), paste your token, pick a dashboard from the dropdown, and keep `Activate immediately on Kindle` enabled.

The token is sent straight to `/mnt/us/extensions/ha_dashboard/ha_profiles.json` on the Kindle and is never saved in Home Assistant options or logged in the HA recorder/history (which is why it lives under `Configure` rather than as a text entity on the device page). Administrators can also trigger the same push from automations using the admin-only `kindle_ha_dashboard.push_ha_profile` action.

### 4. Choose or Create a Dashboard

You can switch dashboards at any time using the `Dashboard` dropdown entity on the Kindle device page (including the built-in `Overview (lovelace)` dashboard). For an E-Ink-friendly layout, creating a dedicated dashboard works best:

1. Open `Settings -> Dashboards -> + Add Dashboard -> New dashboard from scratch`.
2. Enter a title (for example `Kindle`) and URL path `kindle-dashboard`, then click `Create`.
3. Open the new dashboard and click the edit pencil icon. Every view tab (`+`) becomes a swipeable page and top tab on the Kindle.
4. Add cards using the supported types: `tile`, `button`, `light`, `entity`, `gauge`, `entities`, `glance`, `heading`, `history-graph`, `statistics-graph`, and `sensor` (`graph: line`). Aim for 4 to 8 tiles or 1 to 2 charts per view so everything fits cleanly without scrolling.
5. Select the dashboard in Home Assistant (or tap `Refresh` on the Kindle) to load the changes immediately.

### Home Assistant Entities

Once connected, the integration creates one device with 28 entities:

- Controls: `View`, `Dashboard`, `Sleep display dashboard`, `Sleep display mode`, `Frontlight` (on/off and brightness), `Frontlight brightness` (direct `0..24` slider), `Refresh now`, and `Lock now`.
- Sensors: `Battery` (`%`), `Battery voltage` (`mV`), `Battery current` (`mA`), `Charging`, `Wi-Fi signal`, `Active view`, `Last sync`, `Last seen` (timestamp of last poll or sleep-wakeup telemetry push), `IP address`, `Dashboard active`, and `Pattern lock`.
- Configuration & Updates: `Refresh interval`, `Sleep display interval`, `Display language` (`en`/`de`), `Lock mode`, `Lock timeout`, `Autostart`, `Full E-Ink refresh`, `Restart` (triggers a clean system reboot on the Kindle), and `Kindle app` (native Home Assistant `Update` entity that pushes the bundled Kindle app update locally over LAN).

#### Hardware Sensors Across Kindle Models

What telemetry a Kindle can expose depends on the hardware generation:

- Available on most Kindles (`gasgauge-info`, `sysfs`, `lipc`): battery percentage, voltage (`mV`), charge/discharge current (`mA`), remaining capacity (`mAh`), battery temperature (`C`, from `gasgauge-info -k` or `power_supply/temp`), SoC thermal zones, Wi-Fi signal strength, free `/mnt/us` storage, RAM usage, uptime, and magnetic cover/Hall sensor state (where present).
- Model-specific hardware sensors on newer or specialized Kindles: ambient light sensor (Voyage, Oasis, Paperwhite Signature Edition), warm/amber frontlight channel (Oasis 3, Paperwhite 5, Scribe), and accelerometer/orientation (Oasis, Scribe). Non-frontlight models such as the Kindle 4 do not have frontlight hardware.
- Currently the integration exposes battery `%`/`mV`/`mA`, charging, Wi-Fi signal, frontlight, and `Last seen` directly; remaining capacity, temperatures, Hall cover state, and model-specific sensors are planned with capability-based discovery so Home Assistant only creates entities supported by the connected device.

## Sleep Display Mode (2nd Dashboard)

Besides the interactive touch dashboard (which stays awake via a 60-second `powerd` keepalive for instant touch and Home Assistant control), you can configure a second dashboard for low-power display-only use with `rtcwake` deep sleep:

- Pick the second dashboard in Home Assistant via the `Sleep display dashboard` (`Schlaf-Dashboard`) dropdown and set the wakeup interval with `Sleep display interval` (60 to 86400 s). You can also set `SLEEP_DASHBOARD_PATH`, `SLEEP_INTERVAL_SEC`, `SLEEP_GRACE_SEC` (default `20` s), `SLEEP_FRONTLIGHT_LEVEL` (default `0`), and `AUTOSTART_MODE="sleep"` in `config.sh`.
- Toggle it from Home Assistant with the `Sleep display mode` (`Schlaf-Modus`) switch, from the in-app `Menu -> Sleep Display (Low Power)`, or over SSH with `dashboard.sh sleep_start`.
- On initial entry into Sleep Display mode, the Kindle waits `SLEEP_GRACE_SEC` (default 20 seconds) before its first `rtcwake` suspend so you cannot accidentally lock yourself out.
- Fast RTC wakeup cycles + battery telemetry push: `Sleep display mode`, `Sleep display dashboard`, and `Sleep display interval` stay editable in Home Assistant even while the Kindle is asleep. On each scheduled wakeup, the Kindle connects Wi-Fi, pushes its current battery and signal telemetry to Home Assistant (`kindle_ha_dashboard_telemetry` event, updating `Battery` and `Last seen` so battery values stay permanently visible during sleep instead of turning unavailable), checks whether `Sleep display mode` was turned off (switching straight back to the interactive dashboard if so), and otherwise refreshes the second dashboard and goes straight back to `rtcwake` sleep without waiting another 20 seconds.
- Press the power button at any time during `rtcwake` sleep to wake the Kindle early: it detects the manual wakeup, exits Sleep Display mode automatically, and returns straight to the interactive touch dashboard (and Home Assistant syncs the `Sleep display mode` switch back to off).

## 3x3 Pattern Lock

You can enable an Android-style 3x3 touch pattern lock (`LOCK_MODE="off"` by default so you do not lock yourself out). Patterns require at least 4 nodes on the 3x3 grid (`1` top-left through `9` bottom-right); intermediate unvisited nodes along a straight line are included automatically.

Set or clear the pattern on the device or via SSH (only a salted SHA-256 hash is stored in `config.sh`):

- On the Kindle under `Menu -> Options -> Set Pattern (3x3)`, draw the pattern twice to confirm (the dashboard restarts automatically afterward). Use `Remove Pattern` in the same menu to clear it.
- Over SSH or terminal:

```sh
/mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_pattern 1-2-3-6-9
/mnt/us/extensions/ha_dashboard/bin/dashboard.sh clear_pattern
```

Use `LOCK_MODE` in `config.sh` or Home Assistant (`Lock mode`, `Lock timeout`, `Lock now`, `Pattern lock`) to configure behavior:

- `off`: No lock (default).
- `control`: Dashboard stays visible, while switches, frontlight buttons, `IPs`, and Exit prompt for the pattern and stay unlocked for `LOCK_TIMEOUT_SEC` (15 to 600 s, default 60 s).
- `full`: Covers the whole display with the lock screen once the timeout expires.

Five wrong attempts trigger a 30-second lockout.

## In-App Menu & Clients

KUAL only shows a single `HA Dashboard` launch entry. All controls and settings live inside the built-in `Menu` button in the bottom control bar:

- Main menu: return to the dashboard, start `Sleep Display (Low Power)`, run `Update Sleep Display Once` (renders the second dashboard once without entering deep sleep), open `Clients & HA Hosts (IPs)`, open `Options`, or exit completely back to KUAL.
- Options submenu: toggle language (`EN`/`DE`), bottom control bar, autostart flag, Upstart boot service (`Install`/`Installed`), 3x3 pattern setup/removal, lock mode (`off`/`control`/`full`), `Remote Update` (`ON`/`OFF` opt-in for Home Assistant app pushes), or restart the Kindle.
- While the in-app menu or Options submenu is open, the local HTTP API (`:8099`), mDNS, and 60-second keepalive remain active so Home Assistant can still read telemetry and switch the Kindle straight back to a dashboard view.

Tap `IPs` in the bottom control bar (or inside `Menu`) to see every IP address that has contacted the Kindle HTTP API (`:8099`) alongside your saved Home Assistant hosts.

- Switch between `Blacklist` (allow all except blocked IPs, default) and `Allowlist` (only approved IPs may connect; blocked clients get HTTP `403`).
- Tap `Block` or `Allow` next to any client IP. Changes take effect immediately and are saved to `config.sh` (`IP_FILTER_MODE`, `ALLOWED_IPS`, `BLOCKED_IPS`).
- Tap `Use HA` next to any known IP to point the Kindle dashboard to that Home Assistant instance right away.

Because each Home Assistant instance uses its own access token, you can push a server profile straight from Home Assistant without SSH:

- Open **Settings -> Devices & Services -> Kindle HA E-Ink Dashboard -> Configure**, enter your Long-Lived Access Token (the local IPv4 URL is prefilled), and choose whether to activate immediately or just save it for switching on the Kindle.
- Or call the action `kindle_ha_dashboard.push_ha_profile` from Developer Tools / automations.

You can also add profiles over SSH (your active `config.sh` server is saved automatically on startup):
```bash
ssh -p 22 root@192.168.1.50 "/mnt/us/extensions/ha_dashboard/bin/dashboard.sh add_ha http://192.168.1.60:8123 YOUR_LONG_LIVED_TOKEN kindle-dashboard"
```

All saved profiles live in `/mnt/us/extensions/ha_dashboard/ha_profiles.json` on the Kindle (never persisted in Home Assistant's options storage). Once a profile is stored, tapping `Use HA` on that IP switches `HA_URL`, `HA_TOKEN`, and the dashboard path in one tap.

## Pushing Kindle App Updates from Home Assistant

Whenever you update this integration in HACS (or copy a new version into `custom_components/kindle_ha_dashboard/`), Home Assistant compares the bundled Kindle extension (`kindle_bundle.tar.gz`, built deterministically from `extensions/ha_dashboard/` by `scripts/build_bundle.py` and verified byte-for-byte in CI tests) against the Kindle's reported `sw_version` and shows a native `Update` entity (`Kindle app`) whenever a newer version is available.

1. On the Kindle, open `Menu -> Options` and turn on `Remote Update` (`ALLOW_REMOTE_UPDATE=1`, disabled by default).
2. In Home Assistant, click `Install` on the Kindle's `Kindle app` update entity.
3. Home Assistant uploads the bundled `.tar.gz` over LAN (`POST /api/update`) with its SHA-256 checksum. The Kindle verifies the checksum, checks Python/JSON/shell syntax in a temporary staging folder, keeps `config.sh`, `ha_profiles.json`, and `autostart` untouched, installs the updated files atomically (rolling back automatically if any write fails), and restarts the dashboard automatically.

## Security Notes

- `HA_TOKEN` is stored in plain text on the Kindle USB partition (`/mnt/us/extensions/ha_dashboard/config.sh`). Create a dedicated non-admin Home Assistant user and use its token.
- Do not expose port `8099` to the internet. On shared networks, set an `API_TOKEN` in `config.sh` and enter the same token when adding the integration (`POST /api/control` and `POST /api/update` both validate it; `GET /api/status` remains open for discovery).
- Remote app updates (`POST /api/update`) are disabled by default (`ALLOW_REMOTE_UPDATE=0`) and can only be enabled on the Kindle itself (`Menu -> Options -> Remote Update`) or over SSH. On shared networks, combine `ALLOW_REMOTE_UPDATE=1` with `API_TOKEN` or the `Allowlist` IP filter, or turn it back off after updating.
- Avoid putting security-critical entities like door locks, alarm panels, or garage doors on the dashboard if the device is accessible to anyone without lock mode enabled.
- Once setup is complete, disable Telnet (`:23`) and passwordless KOReader SSH (`:2222`) on the Kindle and keep key-based SSH only.
- As usual with KUAL extensions, scripts under `/mnt/us` execute as `root`. Anyone with physical USB access to the Kindle can modify files there.

## Tests & Logs

Run offline unit tests and syntax checks locally:
```powershell
python -m unittest discover -s .\tests -v
```

Run a live self-test directly on the Kindle (checks HA connection, states, history, and renders all views to `/tmp`):
```bash
ssh -p 22 root@192.168.1.50 "python3 /mnt/us/extensions/ha_dashboard/bin/touch_dashboard.py --self-test"
```

Logs are written to RAM at `/tmp/ha_dashboard.log` (rotated at 256 KB) to avoid unnecessary flash wear.
