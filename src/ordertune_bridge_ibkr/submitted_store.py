"""T1-103 H — was diese Bridge schon einmal abgeschickt hat.

## Der Fehler, aus dem das entstanden ist

`_handle_pending` schickt einen Auftrag an IBKR und meldet ihn danach der
Plattform (`ack_order`). Beides sind zwei Schritte, und dazwischen kann alles
passieren. Bis hierher hatte die Bridge kein Gedaechtnis fuer den Zwischenraum:

  1. `place_order` gelingt, der Auftrag lebt bei IBKR.
  2. `ack_order` scheitert — Zeitueberschreitung, 502, WLAN weg.
  3. Der Dispatch bleibt auf der Plattform `pending`.
  4. Fuenf Sekunden spaeter liefert der Abruf ihn erneut aus.
  5. `place_order` laeuft ein zweites Mal. **Zwei Echtauftraege.**

Der Speicher im Arbeitsspeicher (`_TRADES_BY_DISPATCH`) haette Schritt 5
verhindern koennen, wurde vor dem Absenden aber nie gefragt — und er ueberlebt
ohnehin keinen Neustart. `rebuild_dispatch_map` stellt nach einem Neustart nur
die noch OFFENEN Auftraege wieder her; ein bereits ausgefuehrter ist danach
unsichtbar, und genau fuer ihn waere der zweite Auftrag am teuersten.

## Warum eine Datei und kein Zustand im Speicher

Weil der Neustart der Normalfall ist. IBKR meldet TWS taeglich gegen 05:00 MEZ
zwangsweise ab, jede Aktualisierung der Bridge ist ein Neustart, und ein
Notebook geht abends zu. Ein Riegel gegen Doppelauftraege, der bei jedem dieser
Ereignisse vergisst, ist kein Riegel.

## Warum das kein Sackgassen-Riegel ist

Eingetragen wird VOR dem Absenden, ausgetragen nie — die Datei wird nach Alter
beschnitten (`AUFBEWAHRUNG_TAGE`). Ein Dispatch, den die Plattform weiterhin
als offen ausliefert, obwohl wir ihn abgeschickt haben, ist genau der Fall, den
der Rueckweg (`ack`) und der Abgleich (`/orders/unresolved`) aufloesen. Sie
sind dafuer die richtigen Wege; ein zweiter Auftrag ist es nie.

## Was passiert, wenn die Datei nicht geschrieben werden kann

Dann faellt die Bridge auf das Verhalten von vorher zurueck und protokolliert
das laut. Ein schreibgeschuetztes Verzeichnis darf den Handel nicht anhalten —
aber der Nutzer soll wissen, dass ein Riegel fehlt.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from . import paths

log = logging.getLogger(__name__)

DATEINAME = "submitted-dispatches.json"
# T1-494 — welche Vermerke zur Tagesgrenze der Notbremse zaehlen. Eigene Datei,
# damit `DATEINAME` sein Format behaelt und eine aeltere Bridge nach einem
# Zurueckstufen weiter liest, was sie kennt.
ZAEHL_DATEINAME = "brake-day-count.json"

# Wie lange ein Eintrag mitgefuehrt wird. Deutlich mehr als die 24 Stunden, die
# ein Dispatch auf der Plattform gilt, damit der Riegel den Auftrag ueberlebt,
# gegen den er schuetzt — und kurz genug, dass die Datei nicht endlos waechst.
AUFBEWAHRUNG_TAGE = 30


class SubmittedStore:
    """Dispatch-Kennungen, fuer die schon ein Auftrag an IBKR ging.

    Absichtlich klein und ohne Abhaengigkeiten: der Riegel muss auch dann noch
    funktionieren, wenn sonst nichts mehr geht.
    """

    def __init__(self, state_dir: str | Path | None = None) -> None:
        # T1-176 B: ohne Angabe die Ablage aus `paths`. Vorher `./run` —
        # relativ zum Arbeitsverzeichnis, und damit bei einem Start von
        # anderswo ein leerer Riegel.
        basis = paths.run_dir() if state_dir is None else Path(state_dir)
        self._path = basis / DATEINAME
        self._zaehl_path = basis / ZAEHL_DATEINAME
        self._lock = threading.Lock()
        self._eintraege: dict[str, float] = {}
        self._gezaehlt: set[str] = set()
        # Stand der Zaehldatei auf der Platte: neu geschrieben wird nur bei Aenderung.
        self._gezaehlt_gespeichert: set[str] = set()
        self._schreibbar = True
        self._laden()

    # ── Lesen ────────────────────────────────────────────────────────────────

    def bereits_abgeschickt(self, dispatch_id: str) -> bool:
        with self._lock:
            return dispatch_id in self._eintraege

    def anzahl_seit(self, zeitpunkt: float) -> int:
        """T1-471 — wie viele Auftraege seit `zeitpunkt` abgeschickt wurden.

        Grundlage der Tagesgrenze. Aus dieser Datei und nicht aus dem
        Arbeitsspeicher, damit ein Neustart den Zaehler nicht zuruecksetzt.
        """
        with self._lock:
            return sum(1 for wann in self._eintraege.values() if wann >= zeitpunkt)

    def gezaehlt_seit(self, zeitpunkt: float) -> int:
        """T1-494 — wie viele zaehlende Absendungen seit `zeitpunkt`.

        Grundlage der Tagesgrenze. Eine Klammer zaehlt einmal (nur ihr
        Elternteil), ein Ausstieg aus gehaltener Position gar nicht. Am
        2026-12-08 zaehlte jedes Klammer-Bein einzeln, und die Grenze von 100
        stoppte nach einem Release all alle 32 Ausstiege des Tages.
        """
        with self._lock:
            return sum(
                1
                for kennung in self._gezaehlt
                if self._eintraege.get(kennung, 0.0) >= zeitpunkt
            )

    @property
    def schreibbar(self) -> bool:
        """False heisst: der Riegel ueberlebt keinen Neustart. Laut sagen."""
        return self._schreibbar

    # ── Schreiben ────────────────────────────────────────────────────────────

    def vermerken(
        self, dispatch_id: str, *, jetzt: float | None = None, zaehlt: bool = False
    ) -> None:
        """Vor dem Absenden aufrufen, nicht danach.

        Die Reihenfolge ist der ganze Punkt: ein Eintrag ohne Auftrag kostet
        eine ausgelassene Order, die der Nutzer erneut freigeben kann. Ein
        Auftrag ohne Eintrag kostet einen zweiten Echtauftrag.
        """
        with self._lock:
            self._eintraege[dispatch_id] = jetzt if jetzt is not None else time.time()
            if zaehlt:
                self._gezaehlt.add(dispatch_id)
            self._beschneiden()
            self._speichern()

    def vergessen(self, dispatch_id: str) -> None:
        """Nimmt einen Vermerk zurueck — nur wenn das Absenden gescheitert ist.

        Dann liegt bei IBKR nachweislich nichts, und der naechste Abruf darf
        es erneut versuchen.
        """
        with self._lock:
            self._gezaehlt.discard(dispatch_id)
            if self._eintraege.pop(dispatch_id, None) is not None:
                self._speichern()

    # ── Innereien ────────────────────────────────────────────────────────────

    def _beschneiden(self) -> None:
        grenze = time.time() - AUFBEWAHRUNG_TAGE * 24 * 60 * 60
        for kennung, wann in list(self._eintraege.items()):
            if wann < grenze:
                del self._eintraege[kennung]
        self._gezaehlt &= self._eintraege.keys()

    def _laden(self) -> None:
        try:
            roh = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning(
                "Could not read %s (%s). The bridge cannot tell which orders it "
                "already sent in an earlier session. It will not send a second "
                "order for anything your broker still reports as open, but a "
                "dispatch whose acknowledgement never arrived may go out twice.",
                self._path,
                exc,
            )
            return
        try:
            daten = json.loads(roh)
            if isinstance(daten, dict):
                self._eintraege = {
                    str(k): float(v)
                    for k, v in daten.items()
                    if isinstance(v, (int, float))
                }
        except (ValueError, TypeError) as exc:
            # Eine kaputte Datei ist kein Grund, den Handel anzuhalten — aber
            # auch keiner, sie stillschweigend zu ueberschreiben.
            log.warning("Ignoring a damaged %s: %s", self._path, exc)
        self._gezaehlt_laden()

    def _gezaehlt_laden(self) -> None:
        # Fehlt die Datei (erste Version mit T1-494), beginnt der Zaehler bei
        # null. Das ist hoechstens ein Tag mit grosszuegigerer Grenze.
        try:
            daten = json.loads(self._zaehl_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("Ignoring a damaged %s: %s", self._zaehl_path, exc)
            return
        if isinstance(daten, list):
            self._gezaehlt = {str(k) for k in daten} & self._eintraege.keys()
            self._gezaehlt_gespeichert = set(self._gezaehlt)

    def _speichern(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Atomar: ein halb geschriebener Riegel ist schlimmer als keiner.
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._eintraege), encoding="utf-8")
            tmp.replace(self._path)
            if self._gezaehlt != self._gezaehlt_gespeichert:
                zaehl_tmp = self._zaehl_path.with_suffix(".tmp")
                zaehl_tmp.write_text(json.dumps(sorted(self._gezaehlt)), encoding="utf-8")
                zaehl_tmp.replace(self._zaehl_path)
                self._gezaehlt_gespeichert = set(self._gezaehlt)
            for pfad in (self._path, self._zaehl_path):
                try:
                    pfad.chmod(0o600)
                except OSError:  # pragma: no cover - Windows kennt den Modus nicht
                    pass
            self._schreibbar = True
        except OSError as exc:
            if self._schreibbar:
                log.error(
                    "Could not write %s (%s). Orders still go out, but if this "
                    "bridge restarts between sending an order and confirming it "
                    "to Ordertune, that order could be sent a second time. Fix "
                    "the write permissions for this folder.",
                    self._path,
                    exc,
                )
            self._schreibbar = False
