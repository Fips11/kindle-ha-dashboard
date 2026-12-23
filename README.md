# Kindle HA E-Ink Dashboard

A local touch dashboard for jailbroken Kindles (FW 5.x) paired with a Home Assistant custom integration.

The Kindle talks directly to Home Assistant, pulls your Lovelace views, states, and history, and renders them to grayscale PNGs using FBInk. No browser, no headless Chrome, and no external screenshot server needed.

## What it does

* **Touch UI:** Swipe or tap to switch views, toggle lights/switches/scenes, drag vertically on supported cards to adjust values, and tap graphs to cycle `6h` / `24h` / `48h`. Tap the top bar to hide or show the bottom controls.

* **No-SSH pairing:** The Kindle advertises itself via mDNS (`_kindle-ha._tcp.local.`). Home Assistant picks it up automatically, and you can push your HA URL and Long-Lived Access Token straight from the HA UI.

* **Sleep Display mode:** Switch to a second dashboard using `rtcwake` deep sleep. On each scheduled wakeup, the Kindle still pushes battery and Wi-Fi telemetry to HA, checks if you disabled sleep mode remotely, and wakes up immediately if you press the power button.

* **Custom gestures & sliders:** Record multi-stroke `$P` gestures directly on the Kindle to fire HA events, call services, refresh, or enter sleep mode.

* **Home Assistant integration:** Exposes battery and system telemetry, frontlight control, view/dashboard switching, charger triggers, a 3x3 pattern lock, and local LAN updates.

* **Languages:** English (`en`) and German (`de`) on both the Kindle and Home Assistant.

## Requirements

### Kindle (Firmware 5.x)

* **Jailbreak, Hotfix, KUAL, and MRPI:** Follow the guide for your model on the [Kindle Modding Wiki](https://kindlemodding.org/). Drop `.bin` packages into `/mnt/us/mrpackages` and run `;log mrpi` in the search bar.

* **NiLuJe Python 3 & USBNetwork:** Grab both from the [Snapshots of NiLuJe's hacks](https://www.mobileread.com/forums/showthread.php?t=225030) thread on MobileRead:

  * Python 3 (`/mnt/us/python3`) brings `Pillow`, `requests`, `certifi`, and `libevdev`.

  * USBNetwork provides `fbink` (needs `Image=Yes`, check with `fbink -v`) and optional SSH access.

* For standalone FBInk builds or model-specific quirks, check the [MobileRead Kindle Developer's Corner](https://www.mobileread.com/forums/forumdisplay.php?f=150) and [NiLuJe/FBInk](https://github.com/NiLuJe/FBInk).

### Home Assistant (2025.9+)

* A **Long-Lived Access Token** (`Profile -> Security -> Long-Lived Access Tokens`), preferably from a dedicated non-admin user.

* Any Lovelace dashboard (the default `Overview` works, or a dedicated `kindle-dashboard`).

* [HACS](https://hacs.xyz/) if you want UI-based installs and updates.

## Setup

### 1. Install on the Kindle

`extensions/ha_dashboard/config.sh` ships without credentials. If you deploy over SSH regularly, copy `.env.example` to `.env` (git-ignored) and fill in your host/token values, or just pass CLI flags.

#### Over USB (no SSH needed)

Plug the Kindle in (USB Mass Storage mode) and run:

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\install_usb.ps1 -EnableAutostartFlag
```

```bash
# Linux / macOS
./scripts/install_usb.sh --enable-autostart-flag
```

The script auto-detects the Kindle drive/mount point (override with `-KindleDrive E:` or `--mount /path`). Eject safely and open **KUAL -> HA Dashboard**.

#### Over SSH

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\install_ssh.ps1 -KindleHost 192.168.1.50 -EnvFile .\.env -InstallUpstart -RestartTouch
```

```bash
# Linux / macOS
./scripts/install_ssh.sh --host 192.168.1.50 --env-file ./.env --install-upstart --restart-touch
```

When updating an existing install, add `-KeepConfig` (PowerShell) or `--keep-config` (Bash) so your `config.sh` isn't overwritten.

#### Setting up boot autostart later

If you installed over USB, you can install the Upstart boot service right from the Kindle via **`Menu -> Options -> Page 3/4 (Charging & System) -> Install Autostart`** (runs `install_autostart.sh install`, enables autostart, and remounts `/` read-only right after). Or over SSH:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -KindleHost 192.168.1.50 -Action install
```

```bash
./scripts/install_autostart.sh --host 192.168.1.50 --action install
```

### 2. Install the Home Assistant Integration

#### Via HACS

1. Open **HACS** and search for **Kindle HA E-Ink Dashboard**.

   * If it's not in the default store yet, go to **HACS -> Custom repositories**, add `https://github.com/Fips11/kindle-ha-dashboard` as **Integration**, and search again.

2. Download it and restart Home Assistant.

#### Manual deploy over SSH

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\deploy_ha_component.ps1 -HaHost homeassistant.local -User root
```

```bash
# Linux / macOS
./scripts/deploy_ha_component.sh --host homeassistant.local --user root
```

### 3. Pair & Push Credentials

1. Start **KUAL -> HA Dashboard** on the Kindle and open **`Menu -> Options -> HA Instances`**. Tap **`+ Pair New HA Instance (6-digit PIN)`** (or **`Pair`** on an already listed IP) to display a temporary **6-digit PIN** (valid 3 minutes, closes automatically after 3 failed attempts).

2. In Home Assistant, go to **Settings -> Devices & services**:

   * **Same subnet:** The Kindle shows up under **Discovered** via mDNS (`_kindle-ha._tcp.local.`). Click **Configure**.

   * **Manual / VLAN / VPN:** Click **+ Add integration -> Kindle HA E-Ink Dashboard** and either pick a discovered device or enter the IP manually (default port `8099`).

   * **Step 1/2 (HA → Kindle, SPEKE Key Exchange):** Enter the **6-digit Pairing PIN** shown on the Kindle. Both sides run an ephemeral 2048-bit SPEKE Diffie-Hellman exchange to derive a unique per-instance 256-bit API token without sending it over the network (stored encrypted in `ha_profiles.json` on the Kindle).

   * **Step 2/2 (Kindle → HA, Optional HA Token Push):** If the Kindle has no Home Assistant token yet, Home Assistant immediately offers to push a **Long-Lived Access Token** (`Profile -> Security -> Long-Lived Access Tokens`) along with the auto-detected LAN IPv4 HA URL over the newly authenticated channel (or leave blank to skip and do it later under **Configure**, where both pairing and the HA token live in one dialog).

The `HA_TOKEN` goes straight to `/mnt/us/extensions/ha_dashboard/ha_profiles.json` on the Kindle and is never saved in Home Assistant's config entries. You can also manage or push profiles anytime via **Configure (Options)**, the `kindle_ha_dashboard.push_ha_profile` service, or over SSH:

```bash
ssh -p 22 root@192.168.1.50 "/mnt/us/extensions/ha_dashboard/bin/dashboard.sh add_ha http://192.168.1.60:8123 YOUR_LONG_LIVED_TOKEN kindle-dashboard"
```

### 4. Dashboard Setup

You can switch dashboards anytime using the **Dashboard** select entity in HA (including the built-in `Overview`). For a clean E-Ink layout, a dedicated dashboard works best:

1. Go to **Settings -> Dashboards -> + Add Dashboard -> New dashboard from scratch**.

2. Give it a title (e.g. `Kindle`) and URL path `kindle-dashboard`.

3. Every view tab (`+`) becomes a swipeable page and top tab on the Kindle.

4. Supported cards: `tile`, `button`, `light`, `entity`, `gauge`, `entities`, `glance`, `heading`, `history-graph`, `statistics-graph`, `sensor` (`graph: line`), `picture`, `picture-entity`, `horizontal-stack`, `vertical-stack`, and `grid`. Around **4–8 tiles** or **1–2 graphs/pictures** per view usually fits without scrolling.

5. Pick the dashboard in HA (or tap **Refresh** on the Kindle).

## Home Assistant Entities & Services

| Group | Entities | 
| ----- | ----- | 
| **Controls** | `View` (select), `Dashboard` (select), `Frontlight` (light), `Frontlight brightness` (number, `0–24`), `Sleep display mode` (switch), `Sleep display dashboard` (select), `Refresh now` (button), `Lock now` (button), `Gesture` (event: `gesture` / `slider`) | 
| **Telemetry & Diagnostics** | `Battery` (`%`), `Battery voltage` (`mV`), `Battery current` (`mA`), `Battery capacity` (`mAh`), `Battery temperature` (`°C`), `Battery charge cycles`, `Charging` (binary), `Wi-Fi signal`, `Free storage` (`MB`), `Memory usage` (`%`), `System uptime`, `Active view`, `Operating mode` (`interactive` / `sleep` / `offline`), `Last sync`, `Last seen`, `IP address`, `Dashboard active` (binary), `Cover` (binary, Hall sensor), `Pattern lock` (binary) | 
| **Config & Updates** | `Refresh interval` (`30–3600 s`), `Sleep display interval` (`60–86400 s`), `Display language` (`en` / `de`), `Lock mode` (`off` / `control` / `full`), `Lock timeout` (`15–600 s`), `When charging starts`, `When charging ends`, `Autostart` (switch), `Full E-Ink refresh` (button), `Restart` (button), `Kindle app` (update) | 

### Services (Admin)

| Service | What it does | 
| ----- | ----- | 
| `kindle_ha_dashboard.push_ha_profile` | Push a Home Assistant URL, token, and dashboard path to `ha_profiles.json`. | 
| `kindle_ha_dashboard.upsert_gesture` | Add or update a `$P` gesture template or continuous slider. | 
| `kindle_ha_dashboard.delete_gesture` | Remove a gesture template or slider by ID. | 
| `kindle_ha_dashboard.import_gestures` | Replace the Kindle's `gestures.json` from JSON. | 
| `kindle_ha_dashboard.export_gestures` | Fetch the current `gestures.json` from the Kindle. | 

### Notes on Hardware Sensors

* Values come directly from `gasgauge-info`, `sysfs`, `/proc`, and the Hall sensor. Anything a specific Kindle model doesn't expose reports `unknown`.

* Magnetic cover open/close changes are pushed immediately via the `kindle_ha_dashboard_cover` event.

* Ambient light, extra SoC temp sensors, warm frontlight LEDs, and orientation/accelerometer sensors are not exposed.

## Feature Details

### Sleep Display Mode

In interactive mode, the Kindle stays awake via a 60-second `powerd` keepalive so touch and HA commands respond right away. If you're running on battery and want a low-power wall display, use **Sleep Display Mode**:

* **Setup:** Pick a second dashboard via `Sleep display dashboard` and set `Sleep display interval` (`60–86400 s`) in HA, or edit `SLEEP_DASHBOARD_PATH`, `SLEEP_INTERVAL_SEC`, `SLEEP_GRACE_SEC` (default `20 s`), `SLEEP_FRONTLIGHT_LEVEL` (default `0`), `SLEEP_MODE` (`rtcwake` or `active`), and `AUTOSTART_MODE="sleep"` in `config.sh`.

* **Start:** Flip `Sleep display mode` in HA, tap `Menu -> Sleep Display (Low Power)` on the Kindle, or run `dashboard.sh sleep_start` over SSH. The first suspend waits `SLEEP_GRACE_SEC` so you don't lock yourself out immediately.

* **Wakeups & telemetry:** `Sleep display mode`, `Sleep display dashboard`, and `Sleep display interval` stay editable in HA while the Kindle is asleep. On each RTC wakeup, the Kindle connects to Wi-Fi, sends telemetry (`kindle_ha_dashboard_telemetry`, keeping battery sensors from going `unavailable`), checks if sleep mode was turned off in HA (switching back to interactive mode if so), and otherwise updates the screen and goes straight back to `rtcwake` sleep.

* **Manual wakeup:** Pressing the power button during `rtcwake` sleep exits Sleep Display mode right away, returns to the interactive dashboard, and flips the HA switch back to `off`.

* **Charger triggers:** `ON_CHARGE_START` (`wake_interactive`, `sync_only`, `ignore`) and `ON_CHARGE_END` (`wake_interactive`, `sync_only`, `sleep`, `ignore`) can be set in HA or `config.sh`.

### Gestures & Continuous Sliders

Open **`Menu -> Options -> Gestures & Sliders`** on the Kindle to record multi-stroke `$P` gestures (saved to `/mnt/us/extensions/ha_dashboard/gestures.json` once you record at least 2 samples). Short taps and horizontal page swipes stay reserved for navigation.

* **Actions:** Fire a `kindle_ha_dashboard_gesture` event, call any HA service (with optional `service_data`), refresh the screen, or enter Sleep Display mode.

* **Sliders:** Vertical drags on supported cards adjust `light`, `climate`, `cover`, `fan`, `media_player`, `number`, and `input_number` entities directly.

* **Limits:** Max `32` gesture templates, `16` sliders, `5` samples per template, and `256` points per sample.

### 3x3 Pattern Lock

Optional Android-style 3x3 pattern lock (`LOCK_MODE="off"` by default). Patterns need at least 4 nodes (`1` top-left to `9` bottom-right; skipped middle nodes on a straight line are added automatically) and are saved as salted SHA-256 hashes in `config.sh`.

* **On the Kindle:** `Menu -> Options -> Set Pattern (3x3)` (draw twice) or `Remove Pattern`.

* **Over SSH:**

  ```sh
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_pattern 1-2-3-6-9
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh clear_pattern
  ```

* **Modes (`LOCK_MODE` / HA `Lock mode`):**

  * `off`: Disabled.

  * `control`: Dashboard stays visible; entity actions, `Menu`, and `Exit` ask for the pattern and stay unlocked for `LOCK_TIMEOUT_SEC` (`15–600 s`, default `60 s`).

  * `full`: Covers the screen with the lock screen after the timeout.

* 5 wrong tries in a row trigger a 30-second lockout.

### In-App Menu, Language & IP Filtering

KUAL only shows a single `HA Dashboard` entry; everything else is behind the bottom bar's **`Menu`** button (the HTTP API on `:8099`, mDNS, and keepalive keep running while menus are open):

* **Main Menu:** 4 large buttons — `Back to Dashboard`, `Sleep Display (Low Power)`, `Options`, and `Exit App (KUAL)`. Tap the top black header bar on the dashboard anytime to hide/show the bottom control bar.

* **Options (4 thematic pages, navigable via `« Prev` / `Back` / `Next »`):**
  1. **Home Assistant & Updates:** `HA Instances`, `Remote Update` (`ON`/`OFF`).
  2. **Display & Gestures:** Language (`EN`/`DE`), `Gestures & Sliders`.
  3. **Charging & System:** `When Charging Starts`, `When Charging Ends`, `Install Autostart` / `Autostart: ON/OFF`, `Restart Kindle`.
  4. **Security (Pattern Lock):** `Lock Mode`, `Set Pattern (3x3)`, `Remove Pattern`.

* **Language via CLI:**

  ```sh
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_lang de
  /mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_lang en
  ```

* **HA Instances (`Menu -> Options -> HA Instances`):** Lists active, paired, and recently seen LAN HA instances (bounded in RAM for unpaired IPs):

  * Shows both **Pairing status** (`Valid` / `None` / `Revoked`) and **HA-Token status** (`Valid` / `Saved` / `Invalid (401)` / `Missing`) per instance.

  * Tap **`Pair`** (or **`+ Pair New HA Instance`**) to open the 6-digit SPEKE PIN screen, or **`Revoke`** to immediately revoke that instance's API token while keeping its saved `HA_TOKEN`.

  * Tap **`Block`** / **`Allow`** on individual IPs (`BLOCKED_IPS`).

  * Tap **`Use HA`** on any saved profile to switch `HA_URL`, `HA_TOKEN`, and dashboard path in one tap.

### Local LAN App Updates

When you update the HA integration, it compares its bundled Kindle archive (`kindle_bundle.tar.gz`, built deterministically by `scripts/build_bundle.py`) against the Kindle's `sw_version` and shows an update on the **`Kindle app`** update entity:

1. On the Kindle, turn on **`Menu -> Options -> Remote Update`** (`ALLOW_REMOTE_UPDATE=1`, off by default).

2. In Home Assistant, click **Install** on the `Kindle app` update entity.

3. HA uploads the bundle over LAN (`POST /api/update`) with its SHA-256 hash. The Kindle checks the hash, runs Python/JSON/shell syntax checks in a staging folder, keeps your `config.sh`, `ha_profiles.json`, `gestures.json`, and `autostart`, swaps the files atomically (rolling back on error), and restarts.

## Hardware Detection & Overrides

Screen size, touch input, fonts, and Wi-Fi interface are detected automatically:

* **Display:** Probed via `fbink -e` (fallback `fb0` or `758x1024`). Layouts, fonts, and swipe thresholds scale across resolutions like `600x800`, `758x1024`, `1072x1448`, and `1264x1680`.

* **Touch:** Uses `libevdev` on the detected `/dev/input/event*` device with automatic coordinate scaling (`1:1` or normalized ranges like `0..4095`).

* **Fonts:** Looks in `extensions/ha_dashboard/fonts/`, KOReader (`/mnt/us/koreader/fonts/noto/`), and stock Kindle fonts (`/usr/java/lib/fonts/`).

* **Battery:** Reads `gasgauge-info` or `/sys/class/power_supply/`.

If auto-detection misses something on your model, override `FBINK_BIN`, `TOUCH_DEVICE`, `SCREEN_WIDTH`, `SCREEN_HEIGHT`, or `FRONTLIGHT_MAX` in `config.sh`.

## Security Notes

* **Use a non-admin HA user:** `HA_TOKEN` and `API_TOKEN` are stored on the Kindle in device-bound `enc:v1:` format inside `config.sh` and `ha_profiles.json`, derived from the device serial and a 32-byte key in `/var/local/ha_dashboard.key`. If that key or serial changes, just re-push the token from HA or SSH.

* **Mandatory local API authentication (per-instance SPEKE pairing):** By default, no caller is authorized (`POST /api/control` and `POST /api/update` return `401` until paired). Opening **`Menu -> Options -> HA Instances`** on the Kindle starts a 180-second, 3-attempt 6-digit PIN SPEKE Diffie-Hellman handshake (RFC 3526 Group 14, 2048-bit) that derives a unique 256-bit Bearer token per HA instance without transmitting it over the network, stores it device-encrypted (`enc:v1:`) in `ha_profiles.json`, and allows individual revocation anytime. `GET /api/status` stays open for discovery and never exposes tokens.

* **Remote updates are opt-in and pairing-gated:** `ALLOW_REMOTE_UPDATE=0` by default, can only be toggled on the Kindle (or via SSH), cannot be switched on while no paired HA instance (or manual `API_TOKEN`) exists, and turns off automatically if the last pairing is revoked.

* **Sensitive controls:** Keep locks, alarms, or garage doors off dashboards that anyone can tap unless Pattern Lock is on.

* **Lock down the Kindle:** Once everything works, disable Telnet (`:23`) and passwordless KOReader SSH (`:2222`) and stick to key-based SSH. Keep in mind that KUAL extensions under `/mnt/us` run as `root`, so physical USB access means full access.

## Repo Layout, Tests & Logs

```text
├── extensions/ha_dashboard/               # Deployed to /mnt/us/extensions/ha_dashboard/ on the Kindle
├── custom_components/kindle_ha_dashboard/ # HACS-compatible Home Assistant integration
├── scripts/                               # USB, SSH, autostart, HA deploy (.ps1/.sh) & bundle builder
├── system/upstart/ha-dashboard.conf       # Kindle Upstart autostart service template
├── tests/                                 # Offline unit tests & syntax checks
└── .env.example                           # Local host/token template (.env is git-ignored)
```

Run offline unit tests:

```powershell
python -m unittest discover -s .\tests -v
```

Run a live self-test on the Kindle (tests HA connection, states, history, and renders all views to `/tmp`):

```bash
ssh -p 22 root@192.168.1.50 "python3 /mnt/us/extensions/ha_dashboard/bin/touch_dashboard.py --self-test"
```

Logs go to RAM at `/tmp/ha_dashboard.log` (rotated at 256 KB) to avoid flash wear.

## License

[MIT](LICENSE)