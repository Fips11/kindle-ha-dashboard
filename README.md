# Kindle HA E-Ink Dashboard (`ha_dashboard`)

Native **KUAL-Erweiterung** + **Home Assistant Custom Integration** für den **Kindle Paperwhite 2 (`758×1024`, Y8, Python 3.9.8 + USBNet FBInk)**: synchronisiert das HA-Storage-Dashboard (`kindle-dashboard`) per WebSocket/REST/History, rendert Graustufen-Seiten inkl. Verlaufsdiagrammen, verarbeitet Wischgesten/Touch via `libevdev` und stellt den Kindle über eine lokale HTTP-API (`:8099`) sowie mDNS/Zeroconf (`_kindle-ha._tcp.local.`) als vollwertiges HA-Gerät (`16` Entitäten) bereit.

## Projektstruktur

```text
kindle-ha-dashboard/
├── custom_components/
│   └── kindle_ha_dashboard/   # HA Custom Integration (Zeroconf, ConfigFlow, 16 Entities)
├── extensions/ha_dashboard/   # Zielordner auf dem Kindle (/mnt/us/extensions/ha_dashboard/)
│   ├── config.xml             # KUAL-Metadaten
│   ├── menu.json              # Dynamisches KUAL-Menü
│   ├── config.sh              # Konfigurationsvorlage (ohne HA_TOKEN / API_TOKEN)
│   └── bin/
│       ├── common.py          # Gemeinsame Konfiguration, RAM-Log-Rotation & Atomik
│       ├── device_server.py   # HTTP Device-API (:8099) & Pure-Python mDNS-Announcer
│       ├── ha_client.py       # RFC-6455 WebSocket, REST-Session & History-Client
│       ├── eink_renderer.py   # 758x1024 E-Ink-Renderer & Touch-Hitboxen
│       ├── touch_dashboard.py # libevdev Touch-/Wisch-Loop & Wakeup-Pipe für API
│       ├── render_demo.py     # Offline-/Diagnose-Demo-PNG
│       └── dashboard.sh       # POSIX-Controller für KUAL, Firewall (iptables) & Upstart
├── system/upstart/
│   └── ha-dashboard.conf      # Upstart-Autostart-Unit (/etc/upstart/ha-dashboard.conf)
├── scripts/
│   ├── deploy.ps1             # Kindle-Deploy (LF-Konvertierung, Token-Injektion, Upstart)
│   └── deploy_ha_component.ps1 # HA Custom-Component-Deploy via SSH + sudo
└── tests/
    ├── test_dashboard.py      # Offline-Unit-Tests für Kindle-Module
    └── test_ha_component.py   # JSON-, Syntax- & Helper-Tests für HA-Integration
```

## Deploy auf den Kindle

Das Repository enthält **keine Geheimnisse** (`HA_TOKEN=""` in `extensions/ha_dashboard/config.sh`). Das Deploy-Skript liest `HOMEASSISTANT_URL` und `HOMEASSISTANT_TOKEN` aus `f:\Projekte\home-assistant\.env` und injiziert sie ausschließlich in die entfernte `config.sh` auf dem Kindle:

```powershell
# Standard-Deploy der Extension
powershell -ExecutionPolicy Bypass -File .\scripts\deploy.ps1

# Inkl. Upstart-Unit (/etc/upstart/ha-dashboard.conf) & Neustart des Touch-Dashboards
powershell -ExecutionPolicy Bypass -File .\scripts\deploy.ps1 -InstallUpstart -RestartTouch

# Home-Assistant Custom Component deployen
powershell -ExecutionPolicy Bypass -File .\scripts\deploy_ha_component.ps1
```

## Tests

```powershell
# Lokale Offline-Unit-Tests
python -m unittest discover -s .\tests -v

# Live-Self-Test direkt auf dem Kindle (prüft HA-WS, States, History, Gesten & alle Views)
ssh -p 22 root@192.168.178.58 "python3 /mnt/us/extensions/ha_dashboard/bin/touch_dashboard.py --self-test"
```

## Logging & Flash-Schonung

Laufzeitlogs schreiben standardmäßig in den RAM nach `/tmp/ha_dashboard.log` mit automatischer Größenrotation (`256 KB`, 1 Backup-Datei), damit `/mnt/us` (FAT32-Flash) im Dauerbetrieb geschont wird.
