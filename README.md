# ordertune-bridge-ibkr

Bridge-Client für Interactive Brokers, auf Windows **und** Linux. Holt vom User freigegebene Signale aus `interactive.ordertune.com` (früher t1.ordertune.com), führt Orders im privaten IBKR-Depot aus, meldet Depot-State und Order-Results zurück.

**Der Bridge-Client läuft auf einem privaten Virtual Private Server des Nutzers.** Ordertune führt keine Orders im Namen des Nutzers aus. Der Nutzer muss jede Order (oder jede Strategy für maximal 24 Stunden) über die Ordertune-Weboberfläche explizit freigeben, bevor die Bridge sie abholen und in IBKR platzieren darf.

## Voraussetzungen

- Windows-VPS (Windows Server 2019+ oder Windows 10/11 Pro) **oder**
  Linux-VPS (Ubuntu 22.04 LTS, Ubuntu 24.04 LTS, Debian 12; x86_64)
- Interactive Brokers Pro Individual Account (Retail-OAuth wird von IBKR nicht angeboten — Bridge ist der einzige Weg)
- Installiertes **Trader Workstation (TWS)** mit eingeschalteten Handelsberichten
  (`Global Configuration → Export Reports`). **IB Gateway wird seit 0.25.0 nicht mehr
  unterstützt** — es hat keine Berichtsfunktion, und ohne sie lässt sich eine Füllung,
  die während einer Auszeit der Bridge passiert, nicht mehr nachtragen. Siehe
  [SETUP_TWS.md](docs/SETUP_TWS.md)
- Empfohlen: IBC (Interactive Brokers Controller) für tägliche Auto-Login nach 05:00 CET Force-Logout
- Ordertune-Advanced- oder Institutional-Alpha-Subscription mit `allows_ibkr_bridge=true` (im aktuellen Tier-Setting)

## Installation

Jedes Release traegt beide Plattformen. Die Broker-Karte in t1 verlinkt je
Plattform **eine** Datei — `.exe` fuer Windows, `.sh` fuer Linux.

### Windows

1. Download der aktuellen Version aus [Releases](https://github.com/ordertune/bridge-ibkr/releases/latest)
2. Zip entpacken auf dem Windows-VPS
3. `bridge.env`-Datei (aus dem Ordertune-Settings-Wizard heruntergeladen) daneben legen
4. TWS starten und einloggen (API aktiviert, Read-Only-API deaktiviert, Trusted-IP `127.0.0.1` erlaubt, Handelsberichte eingeschaltet)
5. Doppelklick auf `ordertune-bridge-ibkr.exe`

### Linux (x86_64)

```
wget https://github.com/Ordertune/bridge-ibkr/releases/latest/download/ordertune-bridge-ibkr-linux-installer.sh
chmod +x ordertune-bridge-ibkr-linux-installer.sh
sudo ./ordertune-bridge-ibkr-linux-installer.sh
```

Das Skript laedt das Archiv, rechnet die SHA-256-Summe nach, installiert nach
`/opt/ordertune-bridge`, legt den Dienstnutzer an, setzt die systemd-Einheit
und uebergibt an die Kopplung (`--pair`). Es ist lesbarer Text und **kein**
selbstentpackendes Archiv — wer ein Skript mit `sudo` auf eine Maschine laesst,
auf der sein Depot haengt, soll vorher hineinsehen koennen.

Der Handweg aus dem `tar.gz` bleibt gangbar und steht in
[SETUP_LINUX_VPS.md](docs/SETUP_LINUX_VPS.md).

Gekoppelt wird auf einem Server ohne Desktop ueber die Konsole:

```
cd /opt/ordertune-bridge && sudo runuser -u ordertune-bridge -- \
  env HOME=/home/ordertune-bridge ./ordertune-bridge-ibkr --pair
```

Die TWS laeuft auf derselben Maschine und **unter derselben Kennung** wie die
Bridge. Sie braucht ein Display (Xvfb genuegt); das IB Gateway reicht seit
0.25.0 nicht mehr, weil es keine Berichtsfunktion hat.

**Das Berichtsverzeichnis ist der eine Handgriff, den kein Skript abnehmen
kann.** Der Installer legt den Ordner an; eintragen muss ihn ein Mensch im
Dialog der TWS:

| | Windows | Linux |
|---|---|---|
| `Global Configuration -> Export Reports` | `C:\IBExport` | `/home/ordertune-bridge/IBExport` |

Gleicher Ordnername, anderer Elternordner — sonst ist die Einstellung auf
beiden Plattformen identisch. `Export filename` bleibt **leer**, Trennzeichen
ist das **Semikolon**.

Ein Tippfehler faellt dabei nicht auf: die TWS exportiert dann in einen
Ordner, den niemand liest, und es sieht richtig aus. Deshalb nachpruefen statt
glauben:

```
cd /opt/ordertune-bridge && sudo runuser -u ordertune-bridge -- \
  env HOME=/home/ordertune-bridge ./ordertune-bridge-ibkr --check-reports
```

Ausgangscode 0 heisst „das Archiv taugt als Quelle". Details in
[SETUP_LINUX_VPS.md](docs/SETUP_LINUX_VPS.md).

## Konfiguration (`bridge.env`)

Der Setup-Wizard in Ordertune generiert die Datei automatisch. Manuell editierbar für Fortgeschrittene:

```
ORDERTUNE_API_BASE=https://interactive.ordertune.com
ORDERTUNE_BRIDGE_TOKEN=ot_bridge_<hex>
ORDERTUNE_BRIDGE_CONNECTION_ID=<uuid>

IBKR_TWS_HOST=127.0.0.1
IBKR_TWS_PORT=7497
IBKR_TRADING_MODE=paper
IBKR_CLIENT_ID=17

TWS_EXPORT_DIR=C:\IBExport

ORDER_SUBMIT_DELAY_MS=100
LOG_LEVEL=INFO
UPDATE_CHECK_ENABLED=true

# Notbremse (T1-471), nur hier einstellbar
MAX_ORDER_VALUE_PCT=30
MAX_ORDERS_PER_DAY=200
MAX_ORDER_VALUE_USD=
```

## Erste Einrichtung

Fehlt die `bridge.env` beim Doppelklick, öffnet sich ein Einrichtungs-Fenster statt einer Fehlermeldung. Vier Schritte:

1. **`bridge.env` einfügen** — den Block aus Ordertune (Settings → Broker) hineinkopieren. Ein Token wird nie von Hand getippt.
2. **TWS suchen** — die vier IBKR-Standardports werden abgeklopft, der gefundene lässt sich übernehmen. Das ist die häufigste Falle: der Port ist eine Einstellung in TWS und folgt **nicht** aus dem Kontotyp.
3. **Port prüfen**
4. **Zugangsdaten prüfen** — ein echter Aufruf gegen Ordertune.

Sobald die Datei lesbar ist, läuft die Bridge von selbst an, und das Fenster wird zum Cockpit.

Im Reiter **Settings** lassen sich später Port, Client-ID, Log-Level und der Update-Check ändern. Token und Connection-ID stehen dort nur zum Ansehen — ersetzt werden sie, indem eine frische `bridge.env` eingefügt wird. Eine Änderung wird gespeichert und wirkt beim **nächsten Start**; solange ein Auftrag unterwegs ist, wird nicht gespeichert.

## Das Cockpit

Beim Start öffnet die Bridge ein lokales Fenster mit ihrem Zustand — ein Urteil statt eines Protokolls:

- **Oben ein Satz** und vier Lämpchen: TWS, Ordertune, Konto, Order access.
- **Verbindung**: wann der letzte Heartbeat kam (mitlaufend), wann zuletzt Signale abgeholt wurden. Bleibt der Heartbeat über 90 Sekunden aus, wird es als `overdue` markiert.
- **Orders**: die Aufträge, die IBKR gerade zu dieser Bridge kennt — mit denselben Zustandsvokabeln wie das Order Management auf t1. Eine abgelehnte Order trägt IBKRs eigene Begründung.
- **Account**: Währung, Cash, Equity, Bestand. Liegt noch keine Depotauskunft vor, steht dort „no position data yet" und **keine leere Tabelle** — das ist ein Unterschied.
- **Details**: Version, Endpunkt, Fingerprint, Protokollpfad, die letzten 200 Protokollzeilen und ein Knopf „Copy diagnostics" für den Support. Der Zugangstoken ist darin nicht enthalten.

Das Fenster ist Edge im App-Modus; fehlt Edge, öffnet sich der Standardbrowser, und sonst steht die Adresse in der Konsole.

**Es erkennt auch den Fall, den man sonst erst am ersten Auftrag bemerkt:** läuft TWS mit eingeschalteter „Read-Only API", sieht alles gesund aus — Verbindung steht, Heartbeats laufen — und jede Order würde abprallen. Das Cockpit sagt es beim Start.

### Sicherheit und Grenzen

- Der Server hört **ausschliesslich** auf `127.0.0.1`, auf einem vom Betriebssystem gewählten Port, und jede Anfrage braucht ein Token, das bei jedem Start neu erzeugt wird. Es gibt keinen Zugriff von aussen und keinen Firewall-Dialog.
- Die Adresse liegt in `run/cockpit-<client-id>.json` und wird beim Beenden gelöscht.
- **Im Cockpit wird nichts freigegeben, gesendet oder storniert.** Es liest. Freigaben passieren ausschliesslich in der Ordertune-Weboberfläche.
- Ein Fehler im Cockpit hält den Handel nicht auf. Mit `--headless` startet es gar nicht erst.

## Wenn der Start fehlschlägt

Die Bridge beendet sich bei einem Startfehler nicht mehr stillschweigend. Sie zeigt stattdessen einen Klartext-Block: was passiert ist, was zu tun ist, wo die Protokolldatei liegt, und eine feste Kennung für den Support.

```
========================================================================
  BRIDGE COULD NOT START
========================================================================

  WHAT HAPPENED
  Nothing answers on port 7497, but something does elsewhere.

  bridge.env says:  IBKR_TWS_PORT=7497
  Answering ports:  7496 (TWS live)
  ...
  Reference: tws_wrong_port
========================================================================
```

Beim Doppelklick auf die EXE **bleibt das Fenster offen**, bis eine Taste gedrückt wird — vorher schloss Windows es zusammen mit dem Prozess, und die Meldung war nicht lesbar.

Findet die Bridge auf dem konfigurierten Port nichts, klopft sie die IBKR-Standardports ab und nennt, wo sich etwas meldet. Angeboten werden nur die TWS-Ports (7497 Paper / 7496 Live); die Gateway-Ports (4002/4001) werden weiterhin abgeklopft, aber nur, um zu **erklären** — antwortet ausschließlich ein Gateway, sagt die Bridge, was dort fehlt, statt „nichts gefunden" zu melden. Dabei geht **keine API-Anfrage** hinaus: es ist ein reiner Verbindungsversuch, der sofort wieder geschlossen wird.

### `--headless`

```
ordertune-bridge-ibkr.exe --headless
```

Unterdrückt das Warten auf eine Eingabe **und startet das Cockpit nicht**. Für den unbeaufsichtigten Betrieb — IBC, geplante Aufgaben, CI —, wo niemand da ist, der eine Taste drückt oder ein Fenster ansieht. Der Rückgabewert ist derselbe. Ohne den Schalter wartet nur die gepackte EXE; aus dem Quelltext gestartet wartet die Bridge nie.

## Laufverhalten

- **Heartbeat** alle 60 Sekunden: Cash, Equity, Positions + Verbindungszustand an Ordertune (das Vertragsfeld heißt weiterhin `gatewayStatus` — ein Name aus T1-78, der auf dem Draht bleibt)
- **Pending-Poll** alle 5 Sekunden während US-Marktzeit (60s off-hours): holt freigegebene Signale
- **Position-Sizing-Recompute**: Bridge recomputet die Qty gegen die Live-Equity aus TWS. Bei >5% Drift zur Server-Berechnung wird die Order automatisch abgelehnt (der User muss dann neu freigeben)
- **Order-Result-Push**: nach jedem Fill/Cancel/Reject wird ein Result-Event an Ordertune gesendet
- **Update-Check** beim Start: prüft GitHub Latest Release und zeigt Warning bei neuerer Version

## Diagnose: `--probe-foreign`

```
ordertune-bridge-ibkr.exe --probe-foreign
```

Verbindet sich, fragt IBKR dreimal — offene Aufträge über alle Clients,
abgeschlossene des Tages einschliesslich der von Hand in TWS gestellten, sowie
die Ausführungen des Tages —, schreibt auf, was zurückkommt, und beendet sich.

**Es geht dabei kein Auftrag hinaus und keiner wird verändert.** Der Schalter
beantwortet eine einzige Frage: sieht diese Verbindung überhaupt etwas von
Aufträgen, die nicht von der Bridge stammen? Jede Zeile ist als `OURS` oder
`FOREIGN` gekennzeichnet.

## Sicherheit

- **Notbremse (T1-471).** Die Bridge prüft jede Order vor dem Absenden gegen Grenzen, die nur in `bridge.env` auf dieser Maschine stehen und die der Server nicht ändern kann: höchstens `MAX_ORDER_VALUE_PCT` Prozent des Kontowerts aus TWS je Order (Standard 30), optional `MAX_ORDER_VALUE_USD`, und höchstens `MAX_ORDERS_PER_DAY` Orders je UTC-Tag (Standard 200, gezählt aus dem Absende-Vermerk, überlebt den Neustart; eine Klammer aus Einstieg, Stop und Schlussauktion zählt einmal, T1-495). Bewertet wird mit dem höchsten bekannten Preis (TWS, Limit, Referenz des Servers); ein Preis vom Server kann eine Order also nur teurer machen. Eine Order, die eine gehaltene Position nur verkleinert, ist von beiden Grenzen ausgenommen und zählt nicht mit (T1-495): ein Ausstieg bleibt nie an der Notbremse hängen. Ohne jeden Preis entfällt die Wertgrenze für diese Order, die Bridge warnt im Log, die Tagesgrenze gilt weiter (T1-479). Eine gestoppte Order meldet die Bridge als `rejected`, der Grund beginnt mit `local_limit:`. Die Grenzen liegen weit über jeder regulären Order und sollen nur greifen, wenn der Server selbst übernommen wurde.
- Der Access-Token wird nur lokal in `bridge.env` gespeichert. Er kann jederzeit über die Ordertune-Settings widerrufen werden.
- Die Verbindung ist an die VPS-Instanz gebunden: an ihre Hardware (SHA-256-Fingerprint aus Hostname, CPU-ID, MAC-Adresse) und an die Source-IP, unter der sie sich registriert hat. Beides schreibt der Server beim ersten Handshake fest. Läuft die Bridge danach auf anderer Hardware oder aus einem anderen Netz, verweigert der Server die Verbindung, bis der Token rotiert wurde. Die Bridge sollte deshalb auf einem VPS mit fester Ausgangs-IP laufen.
- VPS-Wechsel: alten Token in Ordertune widerrufen, neuen erzeugen, `bridge.env` austauschen, Bridge starten. Der alte Fingerprint wird beim Rotate gecleart, der neue Handshake registriert die neue Hardware.

## Docs

- [Windows-VPS-Setup](docs/SETUP_WINDOWS_VPS.md)
- [Linux-Desktop-Setup](docs/SETUP_LINUX_DESKTOP.md) — der uebliche Weg
- [Linux-Server-Setup](docs/SETUP_LINUX_SERVER.md) — ohne grafische Oberflaeche
- [TWS Setup inklusive Handelsberichte](docs/SETUP_TWS.md)
- [IBC (Auto-Login)](docs/SETUP_IBC.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)

## Development

```bash
python -m venv .venv
source .venv/bin/activate   # or .venv\Scripts\activate on Windows
pip install -e ".[dev]"
pytest
```

## Build

```bash
python build.py
```

Erzeugt `dist/ordertune-bridge-ibkr.exe` (single-file, ~40 MB).

## Lizenz

MIT (siehe [LICENSE](LICENSE)). Wichtig: IBKR Trader Workstation und IB Gateway sind **nicht** in dieser Distribution enthalten — sie müssen vom Nutzer separat von Interactive Brokers bezogen und installiert werden (IBKR-Lizenzbedingungen).
