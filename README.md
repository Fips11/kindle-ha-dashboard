# Kindle HA E-Ink Dashboard

Touch-Dashboard für gejailbreakte Kindles (FW 5.x) mit passender Home-Assistant-Integration.

Der Kindle holt sich die Ansichten, Zustände und Verlaufsdaten direkt von Home Assistant und rendert sie als Graustufen-PNG über FBInk. Seiten lassen sich durch Wischen oder Antippen wechseln, Schalter und Szenen direkt auslösen. Auf Wunsch meldet sich der Kindle über mDNS (`_kindle-ha._tcp.local.`) im Netzwerk und stellt Akkudaten, Frontlight, Seitenwahl und Konfigurationsoptionen als Home-Assistant-Gerät bereit.

## Was man braucht

Auf dem Kindle (FW 5.x):
- Jailbreak, KUAL und MRPI
- NiLuJe Python 3 (`/mnt/us/python3`, bringt Pillow, requests, certifi und libevdev mit)
- FBInk mit Bild-Support (`Image=Yes`, z. B. aus USBNetwork; für SSH-Installation zusätzlich aktiver SSH-Server)

In Home Assistant (ab 2025.1):
- Ein Long-Lived Access Token, am besten von einem eigenen Benutzer ohne Admin-Rechte
- Ein Dashboard mit dem URL-Pfad `kindle-dashboard` (oder später einen anderen Pfad angeben)

## Geräte-Kompatibilität

Auflösung, Fonts, Touch-Device und WLAN-Interface werden beim Start automatisch ermittelt:
- Displaygröße und Modellname kommen aus `fbink -e` (Fallback `fb0` bzw. `758x1024`). Layout, Schriften und Wischschwellen skalieren proportional, z. B. für `600x800`, `758x1024`, `1072x1448` oder `1264x1680`.
- Touch-Events laufen über `libevdev` auf dem gefundenen `/dev/input/event*` inklusive Koordinatenskalierung (egal ob 1:1 oder z. B. `0..4095`).
- Als Schriftart nimmt das Skript Fonts aus `extensions/ha_dashboard/fonts/`, KOReader (`/mnt/us/koreader/fonts/noto/`) oder die eingebauten Kindle-Fonts unter `/usr/java/lib/fonts/`.
- Akkudaten liest es über `gasgauge-info` oder über `/sys/class/power_supply/`.

Falls auf einem Modell etwas nicht automatisch passt, lassen sich `FBINK_BIN`, `TOUCH_DEVICE`, `SCREEN_WIDTH`, `SCREEN_HEIGHT` und `FRONTLIGHT_MAX` in `config.sh` fest eintragen.

## Aufbau des Repos

- `extensions/ha_dashboard/` kommt auf den Kindle nach `/mnt/us/extensions/ha_dashboard/`
- `custom_components/kindle_ha_dashboard/` ist die Home-Assistant-Integration (HACS-kompatibel)
- `scripts/` enthält Installer für USB, SSH, Autostart und HA (jeweils für Windows `.ps1` und Linux `.sh`)
- `system/upstart/ha-dashboard.conf` ist die Vorlage für den Upstart-Autostart auf dem Kindle
- `.env.example` dient als Vorlage für eigene Zugangsdaten und Ziel-IPs (`.env` wird von Git ignoriert)

## Installation auf dem Kindle

Die `config.sh` im Repo enthält keine Zugangsdaten. Wenn du öfter deployst, kannst du `.env.example` nach `.env` kopieren und dort IP/Token hinterlegen, sonst gibst du sie einfach als Parameter an.

### Per USB-Kabel (ohne SSH)

Kindle im USB-Massenspeicher-Modus anstecken und das passende Skript starten:

Windows:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_usb.ps1 -EnableAutostartFlag
```

Linux / macOS:
```bash
./scripts/install_usb.sh --enable-autostart-flag
```

Laufwerk/Mount wird automatisch gesucht (zur Not mit `-KindleDrive E:` bzw. `--mount /pfad` angeben). Danach Kindle sicher auswerfen und in KUAL über `HA Dashboard -> Touch-Dashboard starten` ausführen.

### Per SSH

Windows:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_ssh.ps1 -KindleHost 192.168.1.50 -EnvFile .\.env -InstallUpstart -RestartTouch
```

Linux / macOS:
```bash
./scripts/install_ssh.sh --host 192.168.1.50 --env-file ./.env --install-upstart --restart-touch
```

### Autostart nachträglich einrichten

Wenn per USB installiert wurde, lässt sich der Upstart-Autostart direkt am Kindle aktivieren:

KUAL -> `HA Dashboard` -> `Autostart-Dienst installieren` (ruft `/mnt/us/extensions/ha_dashboard/bin/install_autostart.sh install` auf und hängt `/` danach direkt wieder read-only ein).

Alternativ geht das auch per SSH vom Rechner:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -KindleHost 192.168.1.50 -Action install
```

```bash
./scripts/install_autostart.sh --host 192.168.1.50 --action install
```

## Integration in Home Assistant installieren

Über HACS (als Custom Repository):
1. In HA `HACS -> Integrationen -> Benutzerdefinierte Repositorys` öffnen.
2. `https://github.com/Fips11/kindle-ha-dashboard` mit Kategorie `Integration` hinzufügen.
3. `Kindle HA E-Ink Dashboard` installieren und HA neu starten.

Oder direkt per SSH kopieren:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\deploy_ha_component.ps1 -HaHost homeassistant.local -User root
```
```bash
./scripts/deploy_ha_component.sh --host homeassistant.local --user root
```

Im selben Subnetz taucht der Kindle nach dem Start per Zeroconf unter `Einstellungen -> Geräte & Dienste` auf. Bei Betrieb über VPN oder getrennte Subnetze die Integration einfach manuell mit der Kindle-IP und Port `8099` hinzufügen.

## 3x3-Mustersperre

Optional lässt sich eine 3x3-Wischsperre wie bei Android aktivieren (`LOCK_MODE="off"` ab Werk, damit man sich nicht versehentlich aussperrt). Das Muster muss mindestens 4 Punkte auf dem 3x3-Raster (`1` oben links bis `9` unten rechts) umfassen; zwischendurch übersprungene Punkte auf derselben Linie werden automatisch mitgenommen.

Das Muster wird direkt auf dem Gerät oder per SSH festgelegt (gespeichert wird nur ein gesalzener SHA-256-Hash in `config.sh`):

- Am Kindle im KUAL-Menü unter `HA Dashboard` -> `Muster festlegen (3x3)` das Muster zweimal hintereinander auf dem Touchscreen aufziehen. Über `Muster entfernen` lässt es sich wieder löschen.
- Per SSH oder Terminal:

```sh
/mnt/us/extensions/ha_dashboard/bin/dashboard.sh set_pattern 1-2-3-6-9
/mnt/us/extensions/ha_dashboard/bin/dashboard.sh clear_pattern
```

Über `LOCK_MODE` in `config.sh` oder über Home Assistant (`Sperrmodus`, `Sperr-Timeout`, `Jetzt sperren`, `Mustersperre`) steuerst du das Verhalten:

- `off`: Keine Sperre (Standard).
- `control`: Dashboard bleibt sichtbar, aber Schaltbefehle, Helligkeit und der Exit-Button verlangen erst das Muster und bleiben danach für `LOCK_TIMEOUT_SEC` (15 bis 600 s, Standard 60 s) freigeschaltet.
- `full`: Nach Ablauf des Timeouts überdeckt der Sperrbildschirm die gesamte Anzeige.

Nach 5 falschen Versuchen sperrt die Eingabe für 30 Sekunden.

## Sicherheitshinweise

- Das HA-Token liegt unverschlüsselt auf dem USB-Speicher des Kindles (`/mnt/us/extensions/ha_dashboard/config.sh`). Am besten einen eigenen HA-Benutzer ohne Admin-Rechte anlegen und nur dessen Token benutzen.
- Port `8099` nicht ins Internet freigeben. In geteilten Netzen in `config.sh` ein `API_TOKEN` eintragen und in HA beim Einrichten mit angeben (`POST /api/control` prüft das Token, `GET /api/status` bleibt für Discovery offen).
- Keine sicherheitskritischen Entitäten wie Türschlösser, Alarmanlagen oder Garagentore auf das Display legen, weil jeder im Raum sie ohne Login antippen kann.
- Nach dem Einrichten empfiehlt es sich, Telnet (`:23`) und passwortloses KOReader-SSH (`:2222`) am Kindle abzuschalten und SSH nur über Keys zuzulassen.
- Wie bei KUAL üblich laufen Skripte von `/mnt/us` als `root`. Wer physischen USB-Zugriff auf den Kindle hat, kann darüber Dateien tauschen.

## Tests & Logs

Lokale Unit-Tests und Syntax-Checks laufen ohne Kindle:
```powershell
python -m unittest discover -s .\tests -v
```

Live-Test direkt auf dem Kindle (prüft HA-Verbindung, States, History und rendert alle Ansichten nach `/tmp`):
```bash
ssh -p 22 root@192.168.1.50 "python3 /mnt/us/extensions/ha_dashboard/bin/touch_dashboard.py --self-test"
```

Logs landen im RAM unter `/tmp/ha_dashboard.log` (rotiert bei 256 KB), damit der Flashspeicher geschont bleibt.
