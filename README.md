# Kindle HA E-Ink Dashboard (`ha_dashboard`)

Native **KUAL-Erweiterung** für den **Kindle Paperwhite 2 (`758×1024`, Y8, Python 3.9.8 + USBNet FBInk)**: synchronisiert ein Home-Assistant-Storage-Dashboard (`kindle-dashboard`) über die HA-WebSocket-, REST- und History-API, rendert Graustufen-Seiten inkl. Verlaufsdiagrammen und verarbeitet Wischgesten sowie Touch-Eingaben direkt über `libevdev`.

## Projektstruktur

```text
kindle-ha-dashboard/
├── extensions/ha_dashboard/   # Zielordner auf dem Kindle (/mnt/us/extensions/ha_dashboard/)
│   ├── config.xml             # KUAL-Metadaten
│   ├── menu.json              # Dynamisches KUAL-Menü
│   ├── config.sh              # Konfigurationsvorlage (ohne HA_TOKEN)
│   └── bin/
│       ├── common.py          # Gemeinsame Konfiguration, Logging-Rotation & atomares Schreiben
│       ├── ha_client.py       # RFC-6455 WebSocket, REST-Session & History-Client
│       ├── eink_renderer.py   # 758x1024 E-Ink-Renderer & Touch-Hitboxen
│       ├── touch_dashboard.py # libevdev Touch-/Wisch-Loop & Kindle-UI-Lifecycle
│       ├── render_demo.py     # Offline-/Diagnose-Demo-PNG
│       └── dashboard.sh       # POSIX-Controller für KUAL & Upstart
├── system/upstart/
│   └── ha-dashboard.conf      # Upstart-Autostart-Unit (/etc/upstart/ha-dashboard.conf)
├── scripts/
│   └── deploy.ps1             # OpenSSH-Deploy-Skript (LF-Konvertierung & Token-Injektion)
└── tests/
    └── test_dashboard.py      # Offline-Unit-Tests (unittest)
```

## Deploy auf den Kindle

Das Repository enthält **keine Geheimnisse** (`HA_TOKEN=""` in `extensions/ha_dashboard/config.sh`). Das Deploy-Skript liest `HOMEASSISTANT_URL` und `HOMEASSISTANT_TOKEN` aus `f:\Projekte\home-assistant\.env` und injiziert sie ausschließlich in die entfernte `config.sh` auf dem Kindle:

```powershell
# Standard-Deploy der Extension
powershell -ExecutionPolicy Bypass -File .\scripts\deploy.ps1

# Inkl. Upstart-Unit (/etc/upstart/ha-dashboard.conf) & Neustart des Touch-Dashboards
powershell -ExecutionPolicy Bypass -File .\scripts\deploy.ps1 -InstallUpstart -RestartTouch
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
