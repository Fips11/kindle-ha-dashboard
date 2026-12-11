# Kindle HA E-Ink Dashboard (`ha_dashboard`)

Native **KUAL-Erweiterung** + **Home Assistant Custom Integration** für gejailbreakte Kindle-E-Reader (`FW 5.x`, Python 3.9+ + FBInk): synchronisiert ein HA-Storage-Dashboard (`kindle-dashboard`) per WebSocket/REST/History, passt Layout, Schriftarten, Touch-Achsen und WLAN-Interface automatisch an das jeweilige Kindle-Modell an und stellt den Kindle über HTTP (`:8099`) sowie mDNS/Zeroconf (`_kindle-ha._tcp.local.`) als vollwertiges HA-Gerät (`16` Entitäten) bereit.

## Multi-Geräte-Kompatibilität (Auto-Erkennung)
- **Auflösung & Skalierung:** Liest `viewWidth`/`viewHeight`/`deviceName` aus `fbink -e` (Fallback `fb0` / `758×1024`) und skaliert Kacheln, Schriften, Diagramme sowie Wischschwellen proportional (z. B. `600×800`, `758×1024`, `1072×1448`, `1264×1680`).
- **FBInk & Fonts:** Sucht bevorzugt ein `fbink`-Binary mit PNG-Support (`Image=Yes`) und TrueType-Fonts aus `extensions/ha_dashboard/fonts/`, KOReader (`/mnt/us/koreader/fonts/noto/`) oder Kindle-Stock-Fonts (`/usr/java/lib/fonts/`).
- **Touchscreen & Akku:** Erkennt `/dev/input/event*` per `libevdev` inkl. automatischer Koordinatenskalierung (z. B. `0..4095` oder `1:1`) und liest Akkuwerte via `gasgauge-info` oder `/sys/class/power_supply/`.
- Optional in `config.sh` überschreibbar (`FBINK_BIN`, `TOUCH_DEVICE`, `SCREEN_WIDTH`, `SCREEN_HEIGHT`, `FRONTLIGHT_MAX`).

## Projektstruktur

```text
kindle-ha-dashboard/
├── custom_components/
│   └── kindle_ha_dashboard/    # HA Custom Integration (Zeroconf, ConfigFlow, 16 Entities)
├── extensions/ha_dashboard/    # Zielordner auf dem Kindle (/mnt/us/extensions/ha_dashboard/)
│   ├── config.xml & menu.json  # KUAL-Definition & Menü (inkl. Autostart-Dienst-Install)
│   ├── config.sh               # Konfigurationsvorlage (ohne Secrets)
│   └── bin/
│       ├── common.py           # Config, Hardware-Erkennung, Log-Rotation & Atomik
│       ├── device_server.py    # HTTP Device-API (:8099) & Pure-Python mDNS-Announcer
│       ├── ha_client.py        # RFC-6455 WebSocket, REST-Session & History-Client
│       ├── eink_renderer.py    # Responsiver E-Ink-Renderer & Touch-Hitboxen
│       ├── touch_dashboard.py  # libevdev Touch-/Wisch-Loop & Wakeup-Pipe
│       ├── render_demo.py      # Diagnose-Demo-PNG
│       ├── dashboard.sh        # POSIX-Controller für KUAL, Firewall & Upstart
│       └── install_autostart.sh # On-Device Upstart-Installer (install/uninstall/status)
├── system/upstart/
│   └── ha-dashboard.conf       # Referenz der Upstart-Unit
└── scripts/
    ├── install_usb.ps1 / .sh   # USB-Massenspeicher-Installer (Windows & Linux)
    ├── install_ssh.ps1 / .sh   # SSH-Installer inkl. -InstallUpstart / --install-upstart
    ├── install_autostart.ps1 / .sh # Nachträgliche Autostart-Installation per SSH
    ├── deploy.ps1              # Abwärtskompatibler Wrapper -> install_ssh.ps1
    └── deploy_ha_component.ps1 / .sh # HA Custom Component Installer
```

## Installation (Windows & Linux)

Das Repository enthält **keine Geheimnisse** (`HA_TOKEN=""`, `API_TOKEN=""` in `extensions/ha_dashboard/config.sh`).

### Weg A: Über USB-Kabel (ohne SSH, alle Betriebssysteme)
Kindle im USB-Massenspeicher-Modus anschließen und je nach System ausführen:

```powershell
# Windows (erkennt Kindle-Laufwerk automatisch oder mit -KindleDrive E:)
powershell -ExecutionPolicy Bypass -File .\scripts\install_usb.ps1 -EnableAutostartFlag
```

```bash
# Linux / macOS (erkennt Mount unter /media, /run/media, /mnt, /Volumes)
./scripts/install_usb.sh --enable-autostart-flag
```

Danach Kindle sauber auswerfen, auf dem Kindle **KUAL → HA Dashboard → Touch-Dashboard starten** wählen und für Reboot-Autostart optional **Autostart-Dienst installieren** im KUAL-Menü antippen.

### Weg B: Über SSH (inkl. Autostart-Einrichtung)

```powershell
# Windows (nutzt z. B. f:\Projekte\home-assistant\.env oder -HaUrl / -HaToken)
powershell -ExecutionPolicy Bypass -File .\scripts\install_ssh.ps1 -KindleHost 192.168.178.58 -InstallUpstart -RestartTouch
```

```bash
# Linux / macOS
./scripts/install_ssh.sh --host 192.168.178.58 --env-file ~/.ha.env --install-upstart --restart-touch
```

### Nachträglicher Autostart (nach USB- oder SSH-Installation)
- **Direkt auf dem Kindle:** KUAL → *HA Dashboard* → *Autostart-Dienst installieren* (bzw. im Kindle-Terminal `/bin/sh /mnt/us/extensions/ha_dashboard/bin/install_autostart.sh install`).
- **Per SSH vom PC:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -KindleHost 192.168.178.58 -Action install
  ```
  ```bash
  ./scripts/install_autostart.sh --host 192.168.178.58 --action install
  ```

### Home Assistant Integration installieren

#### Option 1: Über HACS / Community Marketplace (Custom Repository)
1. In Home Assistant **HACS → Integrationen → ⋮ (Menü) → Benutzerdefinierte Repositorys** öffnen.
2. Repository-URL `https://github.com/Fips11/kindle-ha-dashboard` mit Kategorie **Integration** hinzufügen.
3. **Kindle HA E-Ink Dashboard** installieren und Home Assistant neu starten.

#### Option 2: Direkt per Deploy-Skript (Entwicklung / LAN)
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\deploy_ha_component.ps1
```
```bash
./scripts/deploy_ha_component.sh
```

### Release- & Veröffentlichungs-Checkliste (GitHub / HACS)
Das Repository enthält bereits `hacs.json`, `LICENSE` (MIT), `issue_tracker` in `manifest.json` sowie `.github/workflows/validate.yml` (`tests`, `hassfest`, `hacs`). Für die öffentliche Bereitstellung fehlen nur noch:
1. Öffentliches GitHub-Repository **`Fips11/kindle-ha-dashboard`** mit Beschreibung und Topics (`home-assistant`, `hacs`, `kindle`, `e-ink`) anlegen und `main` + Release-Tag `v1.1.0` pushen:
   ```bash
   git remote add origin https://github.com/Fips11/kindle-ha-dashboard.git
   git push -u origin main --tags
   ```
2. Auf GitHub ein Release für `v1.1.0` veröffentlichen.
3. *(Optional für den offiziellen HACS-Standardkatalog)* Icon/Logo in `home-assistant/brands` einreichen, danach `ignore: brands` in `.github/workflows/validate.yml` entfernen und einen PR bei `hacs/default` öffnen.

## Tests & Logging

```powershell
# Lokale Offline-Tests (Unit-Tests, Multi-Auflösung, HA-Component, USB-/Syntax-Checks)
python -m unittest discover -s .\tests -v

# Live-Self-Test auf dem Kindle
ssh -p 22 root@192.168.178.58 "python3 /mnt/us/extensions/ha_dashboard/bin/touch_dashboard.py --self-test"
```

Laufzeitlogs schreiben in den RAM (`/tmp/ha_dashboard.log`, max. `256 KB`), um `/mnt/us` zu schonen.
