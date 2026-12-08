"""ib_insync-Wrapper für die TWS.

Async-first, aber gewrappt in sync-Interface für den Scheduler-basierten
Poll-Loop. ib_insync erlaubt beides via internem util.run().
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from ib_insync import IB, AccountValue, Contract, Order, PortfolioItem

from .account_fx import PLATTFORM_WAEHRUNG, FxErgebnis, loese_kurs_auf
from .order_vocabulary import record_cancel_reason
from .masking import mask_account
from .trading_account import waehle_handelskonto
from .write_access import (
    WRITABLE,
    CONFIRMED as READ_ONLY_CONFIRMED,
    SUSPECTED as READ_ONLY_SUSPECTED,
    VALIDATION_ERROR_CODE,
    WriteAccess,
    classify as classify_write_access,
)

log = logging.getLogger(__name__)

# T1-101 B-2: wie lange auf die Antwort des Auftragskanals gewartet wird. Auf
# einer gesunden Verbindung kommt sie in Millisekunden; unter Schreibschutz
# kommt sie nie. Drei Sekunden sind reichlich Reserve und halten den Start
# kurz, wenn es schiefgeht — bei ib_insync selbst sind es vier.
WRITE_ACCESS_TIMEOUT_S = 3.0

# T1-405: wie oft ein Zugriff, der nicht `writable` ist, neu gemessen wird.
# Jede Messung kann unter Read-Only-API die Schleife bis zu
# `WRITE_ACCESS_TIMEOUT_S` anhalten; alle zehn Minuten sind das 0,5 Promille.
WRITE_ACCESS_RECHECK_INTERVAL_S = 600.0

# TWS-Fehler 326: „Unable to connect as the client id is already in use".
#
# TWS schickt ihn mitten im Handshake und schliesst danach den Socket. Bei
# ib_insync kommt davon nur ein `TimeoutError` ohne Text an — und aus dem
# musste `failures.classify_connect_error` bis hierher raten, ob die
# API-Freigabe fehlt oder die Client-ID belegt ist. Ein Kunde bekam am Ende
# beide Vermutungen und eine leere Zeile, wo der Grund haette stehen sollen.
CLIENT_ID_IN_USE_CODE = 326


class ClientIdInUse(ConnectionError):
    """TWS hat die Verbindung abgelehnt, weil die Client-ID belegt ist.

    Ein `ConnectionError`, damit jeder bestehende Fang weiter greift — die
    Wiederverbindung behandelt ihn wie jeden anderen Fehlversuch. Neu ist nur,
    dass der Grund jetzt gewusst und nicht mehr geraten wird.

    `tws_error_code` ist das Merkmal, an dem `failures` ihn erkennt, ohne
    `ib_insync` zu importieren.
    """

    tws_error_code = CLIENT_ID_IN_USE_CODE

    def __init__(self, client_id: int, tws_text: str) -> None:
        self.client_id = client_id
        self.tws_text = tws_text
        super().__init__(
            f"TWS error {CLIENT_ID_IN_USE_CODE}: client id {client_id} is "
            f"already in use ({tws_text})" if tws_text else
            f"TWS error {CLIENT_ID_IN_USE_CODE}: client id {client_id} is "
            "already in use"
        )


@dataclass
class AccountSnapshot:
    """T1-85 — Betrag und Einheit gehoeren zusammen.

    Bis 0.2.x hiessen diese Felder `cash_usd` und `equity_usd`. Der Name trug
    eine Behauptung ueber die Einheit, die der Client gar nicht pruefen konnte,
    und die bei einem deutschen IBKR-Konto — EUR-basiert, der Normalfall —
    schlicht falsch war. Der einzige Ausweg war, 0 zu melden und zu warnen.

    Jetzt reist die Einheit mit. `currency` ist `None`, wenn der Client sie
    nicht eindeutig bestimmen konnte; das ist eine Aussage und keine Vermutung.
    """

    cash: float
    equity: float
    currency: str | None
    #: T1-99: `None` heisst „ich weiss es gerade nicht", eine leere Liste
    #: heisst „das Konto haelt nichts". Bis 0.5.x gab es nur die leere Liste
    #: fuer beides — und die Plattform las sie als Aussage. Am 2026-08-18
    #: wurden daraus zwei echte Positionen als extern verkauft gebucht.
    positions: list[dict[str, Any]] | None
    gateway_status: str
    # T1-103 O — auf WELCHEM Konto das hier alles passiert.
    #
    # Am 2026-08-19 hat der Owner zwischen Live- (7496) und Papierkonto (7497)
    # gewechselt. Weder das Cockpit noch t1 haben irgendwo gezeigt, welches
    # Konto gerade am Draht haengt — die Zahlen aenderten sich, und man musste
    # aus dem Depotwert raten. Bei einem Werkzeug, das Echtauftraege schickt,
    # ist das die wichtigste Angabe ueberhaupt.
    #
    # `None` heisst „nicht eindeutig bestimmbar" — ein Login mit mehreren
    # Konten. Das ist eine Aussage und keine Vermutung.
    account: str | None = None
    # T1-252 — der GEDREHTE Kurs zur Plattformwaehrung: `equity * fx_rate_usd`
    # ist der Depotwert in USD.
    #
    # Gedreht wird hier und nicht auf der Plattform, weil nur hier die
    # Sammelzeile `BASE` liegt, an der sich die Richtung nachrechnen laesst
    # (`account_fx.richtung_ist_segment_zu_basis`). IBKR fuehrt seine Kurse
    # gegen die Basiswaehrung des Kontos: bei einem EUR-Konto heisst
    # `0,8797124` *1 USD = 0,8797124 EUR*, also die Gegenrichtung. Die
    # Plattform saehe nur eine Zahl und muesste raten — und falsch geraten sind
    # 22,6 Prozent auf jede Stueckzahl.
    #
    # `None` heisst „kein Kurs". Die Plattform blockiert dann wie bisher; ein
    # geratener Kurs waere Genauigkeit, die niemand sieht.
    fx_rate_usd: float | None = None
    # T1-335 — Margin und Tagesergebnis, in der Kontowaehrung.
    #
    # Nur die Felder, die IBKR wirklich geliefert hat; ein fehlender Wert
    # fehlt auch hier, statt als 0 zu erscheinen. `None` heisst „gar nichts
    # erhoben", und `heartbeat` laesst das Feld dann weg.
    metrics: dict[str, float] | None = None


# T1-335: Konto-Tags fuer die Portfolio-Seite, je Tag der Schluessel auf der
# Leitung. Alle Betraege in der Kontowaehrung, also aus derselben Zeile wie
# `NetLiquidation`. `Cushion` ist ein Anteil und kommt ohne Waehrung.
_METRIC_TAGS = {
    "InitMarginReq": "initMargin",
    "MaintMarginReq": "maintMargin",
    "ExcessLiquidity": "excessLiquidity",
    "AvailableFunds": "availableFunds",
    "BuyingPower": "buyingPower",
    "GrossPositionValue": "grossPositionValue",
}
_RATIO_TAGS = {"Cushion": "cushion"}
# Die Felder von ib_insync `PnL` und ihr Name auf der Leitung.
_PNL_FIELDS = {
    "dailyPnL": "dailyPnl",
    "unrealizedPnL": "unrealizedPnl",
    "realizedPnL": "realizedPnl",
}


# Sammelzeilen des Kontos, die keine echte Waehrung benennen.
_AGGREGATE_CURRENCY_MARKERS = {"BASE", ""}

# T1-99: wie lange auf die Antwort der Positionsabfrage gewartet wird. Grosszuegig
# gegenueber dem Verbindungs-Zeitueberlauf von ib_insync (4 s), weil TWS beim
# Start unter Last steht — aber endlich, weil ein haengender Client fuer den
# Nutzer aussieht wie ein abgestuerzter.
POSITIONS_TIMEOUT_S = 20.0

# Das Konto-Abo bekommt dieselbe Frist wie die Positionen: dieselbe Lage beim
# Start, dieselbe Abwaegung zwischen Last und Haengen.
REFERENCE_PRICE_TIMEOUT_S = 4.0
ACCOUNT_VALUES_TIMEOUT_S = 20.0

# Wie oft ein leeres Konto-Abo hoechstens neu angefragt wird. Jeder Versuch
# kann die Schleife bis zu `ACCOUNT_VALUES_TIMEOUT_S` anhalten; alle fuenf
# Minuten ist das vertretbar, jede Minute waere es ein Drittel der Zeit.
ACCOUNT_RESUBSCRIBE_INTERVAL_S = 300.0

# T1-152: die Auffanggrenze fuer JEDE Abfrage, die ueber `IB._run()` laeuft.
#
# ## Woher sie kommt
#
# Am 2026-09-04 stand die Bridge zwei Stunden und vier Minuten in einem
# einzigen `reqAllOpenOrders()`. TWS hat auf diese eine Anfrage kein
# `openOrderEnd` geschickt, und der Aufruf hat keine Frist. Der Vorgang lief
# dabei weiter — `reqAllOpenOrders` wartet ueber die Ereignisschleife, pumpt sie
# also weiter: `updatePortfolio` kam weiter, und die Rueckrufe an
# `orderStatusEvent` feuerten zwischendurch sogar noch. Nur der Faden mit
# Heartbeat und Auftragsabruf stand. Ein Fenster voller frischer Zeilen, kein
# Absturz, keine Fehlermeldung — und trotzdem seit zwei Stunden kein
# Lebenszeichen nach draussen.
#
# ## Warum als Vorgabe und nicht je Aufrufstelle
#
# Die Fehlerklasse war bekannt: der Kommentar ueber `_probe_write_access` nennt
# sie seit T1-103 beim Namen. Der Riegel wurde damals an EINER Stelle gelegt.
# Vier Abfragen blieben ohne Grenze, und es traf genau eine davon. Eine Frist je
# Aufrufstelle schuetzt nur die Stellen, an die jemand gedacht hat — diese hier
# gilt auch fuer die, die spaeter dazukommen.
#
# ## Was sie NICHT beruehrt
#
# `IB.run` und `IB.sleep` sind `staticmethod(util.run)` bzw.
# `staticmethod(util.sleep)` und gehen an `_run()` vorbei. Damit bleiben die
# beiden engeren Fristen oben unveraendert gueltig, und `sleep()` — der
# Pumpvorgang der Ereignisschleife, der gar keine Grenze haben darf — bekommt
# auch keine.
#
# ## Die Zahl
#
# Ein vollstaendiger Takt braucht rund 135 ms. Was 15 Sekunden nicht schafft,
# ist nicht langsam, sondern kaputt. Schlimmster Fall sind fuenf begrenzte
# Abfragen in einem Takt (75 s); der Heartbeat geht als erstes raus, die
# Verzoegerung trifft also erst den naechsten — Luecke rund 135 s. Der
# Offline-Alarm der Plattform loest bei 300 s aus.
REQUEST_TIMEOUT_S = 15.0


def _opt(value: Any) -> float | None:
    """Eine Zahl, oder nichts — aber nie eine erfundene Null.

    IBKR liefert fuer nicht abonnierte Marktdaten `nan` oder `None`. Beides als
    0 zu melden waere eine Aussage ueber einen Marktwert, den niemand kennt.
    """
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN faellt raus


def resolve_account_currency(acct_values: list[AccountValue]) -> str | None:
    """Die Waehrung, in der das Konto seinen Depotwert meldet.

    IBKR fuehrt zu `NetLiquidation` eine Zeile je Waehrungssegment plus eine
    Sammelzeile mit der Kennung `BASE`. Die Sammelzeile benennt keine Waehrung
    und faellt deshalb raus.

    Bleibt genau eine Waehrung uebrig, ist sie die Antwort. Bleiben mehrere,
    gibt es hier bewusst **keine** Antwort: welche davon der Depotwert des
    Kontos ist und welche ein Segment darin, laesst sich aus diesen Zeilen
    nicht entscheiden. Ein Fehlgriff waere ein stiller Faktor auf jede
    Stueckzahl — genau die Fehlerklasse, gegen die T1-78 angetreten ist.
    Lieber `None`, das die Plattform laut blockiert.
    """
    currencies = {
        v.currency.upper()
        for v in acct_values
        if v.tag == "NetLiquidation"
        and v.currency
        and v.currency.upper() not in _AGGREGATE_CURRENCY_MARKERS
    }
    if len(currencies) == 1:
        return next(iter(currencies))
    return None


class IbkrClient:
    # ADV-12: die Konten, an die ein Bridge-Login senden darf. `None`: die
    # Plattform kennt das Feld nicht, es gilt allein `_vorgabe_konto`.
    _konten: tuple[str, ...] | None = None
    # ADV-12: das Konto, fuer das gerade gelesen oder gehandelt wird; gesetzt
    # nur ueber `fuer_konto` oder `fokus_setzen`.
    _fokus: str | None = None

    def __init__(self, host: str, port: int, client_id: int) -> None:
        self._host = host
        self._port = port
        self._client_id = client_id
        self._ib = IB()
        # T1-414: das von der Plattform festgelegte Handelskonto. `None`
        # heisst „keine Vorgabe"; dann gilt die alte Regel (genau ein Konto).
        self._vorgabe_konto: str | None = None
        self._vorgabe_gewarnt: str | None = None
        # T1-421: fuer welches Konto `reqAccountUpdates` schon angefragt wurde.
        self._portfolio_abo_konto: str | None = None
        # T1-152: keine Abfrage an TWS darf mehr unbegrenzt warten. Begruendung
        # samt Vorfall an der Konstanten.
        self._ib.RequestTimeout = REQUEST_TIMEOUT_S
        # T1-99: hat die Positionsabfrage in DIESER Sitzung je geantwortet?
        # Nicht „sind Zeilen angekommen" — ein leeres Depot liefert keine
        # Zeilen und ist trotzdem eine gueltige Auskunft. Es zaehlt, dass die
        # Abfrage abgeschlossen wurde.
        self._positions_known = False
        # Wann das Konto-Abo zuletzt neu angefragt wurde (`time.monotonic`).
        # `None` heisst: in dieser Sitzung noch nie.
        self._account_resubscribed_at: float | None = None
        self._multi_account_warned = False
        # T1-252: derselbe Grund wie oben — ein Zustand, kein Ereignis.
        self._fx_logged = False
        # T1-101 B-2: die 321er aus dem Verbindungsfenster, mit ihrem Text.
        self._validation_errors: list[str] = []
        # Der Text eines 326ers aus dem laufenden Verbindungsversuch, oder
        # `None`. Je Versuch geleert, wie die 321er.
        self._client_id_refused: str | None = None
        self._write_access = WriteAccess()
        # T1-405: wann der Zugriff zuletzt gemessen wurde (`time.monotonic`).
        self._write_access_checked_at: float | None = None
        # T1-152d: haengt der Fehler-Rueckruf schon? Seit es eine
        # Wiederverbindung gibt, laeuft `connect()` mehr als einmal.
        self._error_hook_attached = False
        # T1-335: fuer welches Konto in DIESER Sitzung `reqPnL` laeuft.
        # ib_insync verweigert ein zweites Abo fuer dasselbe Konto, und nach
        # einer Trennung ist das alte weg. Deshalb je Sitzung geleert.
        self._pnl_account: str | None = None
        # ADV-12: bei mehreren Konten laeuft je Konto ein eigenes P&L-Abo.
        self._pnl_konten: set[str] = set()

    def _on_error(self, reqId: int, errorCode: int, errorString: str, *_: Any) -> None:
        """Sammelt die Fehler, die TWS von sich aus schickt.

        Die 321er zur Diagnose, und seit T1-318 der Grund einer 202 — beides
        wird nur abgelegt. Dieser Rueckruf darf nichts entscheiden.
        """
        if errorCode == VALIDATION_ERROR_CODE:
            self._validation_errors.append(str(errorString or "").strip())
        # Am Code erkannt, nie am Text: der Wortlaut ist lokalisiert.
        if errorCode == CLIENT_ID_IN_USE_CODE:
            self._client_id_refused = str(errorString or "").strip()
        # T1-318: der Grund einer Stornobestaetigung. ib_insync haengt ihn
        # nicht an `trade.log`; ohne diese Zeile erreicht er t1 nie.
        record_cancel_reason(reqId, errorCode, str(errorString or ""))

    def connect(self) -> None:
        """Verbindet — und vertraegt es, ein zweites Mal gerufen zu werden.

        ## T1-152d: warum das zaehlt

        Bis 0.21.0 lief diese Methode genau einmal je Vorgang. Seit es eine
        Wiederverbindung gibt, laeuft sie nach jedem TWS-Neustart erneut, und
        zwei Zeilen darin waren dafuer nicht gebaut:

        * Das Anhaengen des Fehler-Rueckrufs. Ein zweites `+=` haengt ihn ein
          zweites Mal an, und jede 321er-Meldung stuende doppelt in der Liste.
        * Die Befundliste selbst. Sie wurde nie geleert — eine 321er-Meldung
          aus der Sitzung von gestern wuerde die Schreibrechte der heutigen als
          eingeschraenkt einstufen. Das Ergebnis waere eine Bridge, die
          grundlos jeden Auftrag fuer aussichtslos haelt, und zwar stumm.

        Beides gehoert an DIESE Stelle und nicht in die Wiederverbindung: wer
        `connect()` ruft, beginnt eine neue Sitzung, und was die vorige gesehen
        hat, ist kein Befund ueber die neue.
        """
        log.info("Connecting to IBKR TWS at %s:%d (client-id=%d)",
                 self._host, self._port, self._client_id)
        # VOR dem Verbinden angehaengt: der 321er kommt rund eine Zehntel-
        # sekunde nach den Positionen, also mitten im Verbindungsvorgang.
        # Danach angehaengt waere er schon durch.
        if not self._error_hook_attached:
            self._ib.errorEvent += self._on_error
            self._error_hook_attached = True
        # T1-152d: der Befund der vorigen Sitzung faellt hier weg, nicht spaeter.
        # `_positions_known` ebenso — solange die neue Abfrage nicht geantwortet
        # hat, weiss diese Sitzung nichts ueber das Depot.
        self._validation_errors.clear()
        self._positions_known = False
        self._account_resubscribed_at = None
        self._portfolio_abo_konto = None
        self._client_id_refused = None
        self._pnl_account = None
        self._pnl_konten = set()
        try:
            self._ib.connect(self._host, self._port, clientId=self._client_id)
        except Exception as exc:
            # Hat TWS im Handshake 326 gesagt, ist das DER Grund — egal, als
            # welche Ausnahme ib_insync den geschlossenen Socket meldet.
            if self._client_id_refused is not None:
                raise ClientIdInUse(self._client_id, self._client_id_refused) from exc
            raise
        log.info("Connected to IBKR TWS.")
        self._confirm_positions_subscription()
        self._confirm_account_subscription()
        self._confirm_write_access()

    def _confirm_write_access(self) -> None:
        """T1-101 B-2 — antwortet der Auftragskanal ueberhaupt?

        Das sprachunabhaengige Signal. Unter Schreibschutz beantwortet TWS die
        Auftragsanfrage nicht; `ib_insync` laesst sie beim Verbinden deshalb
        ganz aus, wenn man ihm `readonly=True` mitgibt. Hier wird sie
        ausdruecklich gestellt und ihr Ausbleiben gemessen.

        **Es ist eine reine Leseanfrage.** Es geht kein Auftrag hinaus und
        keiner wird veraendert. Auf einer gesunden Verbindung antwortet sie in
        Millisekunden, auch wenn gar kein Auftrag offen ist.

        ## Es muss `reqOpenOrders` sein, NICHT `reqAllOpenOrders`

        Am 2026-08-19 gemessen, an einer TWS mit eingeschaltetem Schreibschutz:

          * `reqOpenOrders` — die eigenen Auftraege — wird **verweigert**.
          * `reqAllOpenOrders` — alle Clients — **antwortet weiterhin** und
            liefert sogar die von Hand gestellte Order.

        Wer das hier auf `reqAllOpenOrders` umstellt, weil es „dasselbe" tut,
        schaltet die Erkennung ab: sie wuerde nie wieder ausloesen, und zwar
        stumm. Und stumm ist hier das Schlimmste, was passieren kann — unter
        Schreibschutz sieht die Bridge kerngesund aus, meldet Herzschlaege und
        laesst jeden Auftrag abprallen.

        Die Frist ist ebenfalls tragend: `IB.reqCompletedOrders` und
        `IB.reqAllOpenOrders` laufen ueber `_run()` **ohne** Frist, und unter
        Schreibschutz haengt der erste davon endlos (Fehler 321 kommt mit
        `reqId -1` und loest die wartende Anfrage nicht auf). Siehe T1-103.
        """
        beantwortet = True
        try:
            self._ib.run(
                self._ib.reqOpenOrdersAsync(), timeout=WRITE_ACCESS_TIMEOUT_S
            )
        except Exception:
            beantwortet = False

        self._write_access = classify_write_access(
            validation_errors=list(self._validation_errors),
            open_orders_answered=beantwortet,
        )
        self._write_access_checked_at = time.monotonic()

        if self._write_access.state == READ_ONLY_CONFIRMED:
            log.error(
                "TWS is running with Read-Only API. Everything else looks "
                "healthy — positions arrive, heartbeats go out — but every "
                "order will be rejected. Turn off 'Read-Only API' in the API "
                "settings and restart TWS. IBKR said: %s",
                self._write_access.detail,
            )
        elif self._write_access.state == READ_ONLY_SUSPECTED:
            log.warning(
                "TWS did not answer the open-orders request within %.0fs. "
                "Read-Only API is the usual cause; orders would be rejected.",
                WRITE_ACCESS_TIMEOUT_S,
            )

    def write_access(self) -> WriteAccess:
        return self._write_access

    def recheck_write_access_if_due(
        self, *, now: float | None = None
    ) -> bool:
        """T1-405 — misst den Zugriff neu, wenn er nicht `writable` ist.

        Bis 0.35.1 wurde er nur in `connect()` gemessen. Eine Vermutung aus
        einem langsamen TWS-Start (`read_only_suspected`) blieb damit bis zum
        naechsten Neustart stehen, und wer Read-Only-API in TWS abschaltete,
        sah es erst nach einem Neustart der Bridge.

        `writable` wird nicht nachgemessen: der Schalter wirkt erst nach einem
        TWS-Neustart, und danach misst `connect()` ohnehin.

        Die 321er dieser Sitzung bleiben bewusst stehen: TWS schickt sie beim
        Verbinden, nicht je Anfrage. Antwortet der Auftragskanal jetzt, gilt
        ohnehin `writable`; antwortet er nicht, waere ein geleerter Befund ein
        Rueckschritt von „bestaetigt" auf „vermutet".

        Gibt zurueck, ob gemessen wurde.
        """
        if self._write_access.state == WRITABLE:
            return False
        jetzt = time.monotonic() if now is None else now
        # Als Frist-Zeitpunkt verglichen, nicht als Differenz: bei grossen
        # monotonic-Werten (Windows zaehlt ab Systemstart) ergibt
        # `(t0 + 300) - t0` mitunter 299.99999999994, und die faellige
        # Messung fiel um eine Rundung aus (Windows-CI, 08.12.2026).
        if (
            self._write_access_checked_at is not None
            and jetzt
            < self._write_access_checked_at + WRITE_ACCESS_RECHECK_INTERVAL_S
        ):
            return False
        vorher = self._write_access.state
        self._confirm_write_access()
        if self._write_access.state != vorher:
            log.info(
                "Order access re-checked: %s -> %s",
                vorher,
                self._write_access.state,
            )
        return True

    def _confirm_positions_subscription(self) -> None:
        """T1-99 — die Positionsabfrage ausdruecklich abwarten.

        ## Warum das nicht schon durch `connect()` erledigt ist

        ib_insync fragt beim Verbinden Positionen UND Kontodaten an und
        schluckt einen Zeitueberlauf bei beidem. Am 2026-08-18 lief genau das
        Konto-Abo in einen Zeitueberlauf (`account updates for U... request
        timed out`), waehrend die Positionen ankamen — sichtbar im Protokoll,
        unsichtbar im Code. Danach war `portfolio()` leer und `positions()`
        gefuellt, und die Bridge las ausgerechnet das leere.

        Hier wird die Abfrage deshalb ein zweites Mal gestellt und ihr
        Abschluss abgewartet. Antwortet sie, ist die Auskunft belastbar — auch
        wenn sie leer ist. Antwortet sie nicht, schweigt der Heartbeat lieber,
        als ein leeres Depot zu behaupten.

        Der Zeitueberlauf ist hart begrenzt: ein Warten ohne Grenze wuerde die
        Bridge beim Start haengen lassen, und ein haengender Client meldet
        keinen Herzschlag — fuer den Nutzer nicht von einem Absturz zu
        unterscheiden.
        """
        try:
            self._ib.run(
                self._ib.reqPositionsAsync(), timeout=POSITIONS_TIMEOUT_S
            )
        except Exception as exc:
            self._positions_known = False
            log.warning(
                "IBKR did not answer the positions request within %.0fs (%s). "
                "Ordertune will be told that the portfolio is unknown rather "
                "than empty, so no position gets booked as sold. Model exits "
                "stay blocked until the answer arrives.",
                POSITIONS_TIMEOUT_S,
                exc,
            )
            return
        self._positions_known = True
        log.info(
            "Portfolio subscription confirmed — %d position(s) reported.",
            len(self._ib.positions()),
        )

    def _confirm_account_subscription(self) -> None:
        """Das Konto-Abo nach dem Verbinden pruefen — dieselbe Luecke wie T1-99.

        `_confirm_positions_subscription` hat am 2026-08-18 die Positionen aus
        dem Zeitueberlauf geholt. Das Konto-Abo, das damals ausgefallen war
        (`account updates for U... request timed out`), blieb ungeprueft.

        Gemessen beim Owner am 2026-10-14: TWS verbunden, Herzschlag gruen, und
        ueber Stunden kein einziger Kontowert. Die Bridge meldete Waehrung
        `null` und Depotwert 0, die Plattform zeigte „could not determine your
        account currency", und die Mengenrechnung stand. Erst die naechste
        Wiederverbindung hat es aufgeloest — denn ib_insync fragt das Abo nur
        beim Verbinden an und nie wieder.
        """
        if self._ib.accountValues():
            return
        self._resubscribe_account_values(force=True)

    def _resubscribe_account_values(self, *, force: bool = False) -> bool:
        """Das Konto-Abo erneut anfragen. `True`, wenn danach Werte da sind.

        Begrenzt auf einen Versuch je `ACCOUNT_RESUBSCRIBE_INTERVAL_S`, ausser
        direkt nach dem Verbinden (`force`). Bei genau einem Konto ueber
        `reqAccountUpdates`, bei mehreren je Konto ueber den Multi-Kanal —
        dieselbe Wahl, die ib_insync beim Verbinden trifft.
        """
        jetzt = time.monotonic()
        if (
            not force
            and self._account_resubscribed_at is not None
            and jetzt - self._account_resubscribed_at < ACCOUNT_RESUBSCRIBE_INTERVAL_S
        ):
            return False
        self._account_resubscribed_at = jetzt

        try:
            konten = [a for a in self._ib.managedAccounts() if a]
        except Exception:  # pragma: no cover - defensiv
            konten = []
        if not konten:
            log.warning(
                "No account values from TWS, and TWS has not named an account "
                "yet. Will ask again in %.0fs.",
                ACCOUNT_RESUBSCRIBE_INTERVAL_S,
            )
            return False

        try:
            if len(konten) == 1:
                self._ib.run(
                    self._ib.reqAccountUpdatesAsync(konten[0]),
                    timeout=ACCOUNT_VALUES_TIMEOUT_S,
                )
            else:
                for konto in konten:
                    self._ib.run(
                        self._ib.reqAccountUpdatesMultiAsync(konto),
                        timeout=ACCOUNT_VALUES_TIMEOUT_S,
                    )
        except Exception as exc:
            log.warning(
                "Asked TWS again for the account values, but it did not answer "
                "within %.0fs (%s: %s). Will ask again in %.0fs.",
                ACCOUNT_VALUES_TIMEOUT_S,
                type(exc).__name__,
                exc,
                ACCOUNT_RESUBSCRIBE_INTERVAL_S,
            )

        if self._ib.accountValues():
            log.info("Account values received from TWS after asking again.")
            return True
        return False

    def disconnect(self) -> None:
        if self._ib.isConnected():
            self._ib.disconnect()

    def is_connected(self) -> bool:
        return self._ib.isConnected()

    def _account_values(self, account: str | None) -> list[AccountValue]:
        """T1-414 — die Kontowerte, nur des Handelskontos.

        Bis hierher lasen `account_snapshot` und `get_live_equity` ueber ALLE
        Konten des Logins, und der Depotwert war der des zuletzt gelesenen
        (Fall 2026-11-16: 1 Mio. statt rund 50.000). Ohne Handelskonto bleibt
        es wie bisher; die Plattform sperrt dann Einstiege, weil sie kein Konto
        gemeldet bekommt.

        Leeres Ergebnis bei stehender Verbindung: neu anfragen statt bis zur
        naechsten Wiederverbindung `null` zu melden (siehe
        `_confirm_account_subscription`). Geprueft wird NACH dem Filter, sonst
        verdeckten die Werte anderer Konten ein leeres Handelskonto.
        """

        # ADV-12: im Block `fuer_konto` nie ueber alle Konten lesen.
        if account is None and self._fokus is not None:
            return []

        def lesen() -> list[AccountValue]:
            werte: list[AccountValue] = self._ib.accountValues()
            if account is None:
                return werte
            return [v for v in werte if getattr(v, "account", "") == account]

        werte = lesen()
        if not werte and self._resubscribe_account_values():
            werte = lesen()
        return werte

    def account_snapshot(self) -> AccountSnapshot:
        """Read cash, equity, currency and positions from IBKR.

        T1-85: bis 0.2.x hat diese Methode ausschliesslich nach USD-Zeilen
        gesucht und bei einem EUR-Konto 0 gemeldet — laut, aber unbrauchbar.
        Sie meldet jetzt den tatsaechlichen Depotwert **samt** Waehrung und
        ueberlaesst der Plattform die Entscheidung, ob daraus eine Stueckzahl
        werden darf.

        Beide Betraege stammen aus **derselben** Waehrung. Cash aus einem
        Segment und Depotwert aus einem anderen zu mischen ergaebe ein Paar,
        das zueinander nicht passt, und niemand saehe es an den Zahlen.
        """
        account = self._trading_account()
        acct_values = self._account_values(account)
        currency = resolve_account_currency(acct_values)

        cash = 0.0
        equity = 0.0
        if currency is not None:
            for v in acct_values:
                if v.currency.upper() != currency:
                    continue
                if v.tag == "TotalCashValue":
                    cash = float(v.value)
                elif v.tag == "NetLiquidation":
                    equity = float(v.value)

        self._log_account_currency(acct_values, currency, equity)

        # T1-252: die Waehrung wird NICHT zweimal hergeleitet. `loese_kurs_auf`
        # bekommt das Ergebnis von oben — zwei Herleitungen derselben Sache
        # sind zwei Gelegenheiten, verschieden zu antworten.
        fx = loese_kurs_auf(acct_values, currency)
        self._log_fx(currency, fx)

        positions = self._positions()

        return AccountSnapshot(
            cash=cash,
            equity=equity,
            currency=currency,
            positions=positions,
            gateway_status="connected" if self._ib.isConnected() else "disconnected",
            account=account,
            fx_rate_usd=fx.kurs,
            metrics=self._account_metrics(acct_values, currency, account),
        )

    def _account_metrics(
        self,
        acct_values: list[AccountValue],
        currency: str | None,
        account: str | None,
    ) -> dict[str, float] | None:
        """T1-335 — Margin und Tagesergebnis fuer die Portfolio-Seite.

        Nur fuer genau ein Konto mit bekannter Waehrung. Bei mehreren Konten
        rechnet die Plattform ohnehin nichts zusammen (T1-107), und ohne
        Waehrung waeren die Betraege Zahlen ohne Einheit.

        Ein Fehler hier darf den Herzschlag nie aufhalten: im Zweifel fehlen
        die Felder, und die Seite zeigt den Hinweis auf die neue Bridge.
        """
        if currency is None or not account:
            return None
        metrics: dict[str, float] = {}
        for v in acct_values:
            konto = getattr(v, "account", None)
            if konto and konto != account:
                continue
            if v.tag in _METRIC_TAGS and v.currency.upper() == currency:
                wert = _opt(v.value)
                if wert is not None:
                    metrics[_METRIC_TAGS[v.tag]] = wert
            elif v.tag in _RATIO_TAGS:
                wert = _opt(v.value)
                if wert is not None:
                    metrics[_RATIO_TAGS[v.tag]] = wert
        metrics.update(self._pnl(account))
        return metrics or None

    def _pnl(self, account: str) -> dict[str, float]:
        """Tagesergebnis aus `reqPnL`, in der Kontowaehrung.

        Das Abo wird beim ersten Herzschlag der Sitzung gestellt und liefert
        danach laufend. Der erste Herzschlag hat deshalb meist noch keine
        Werte; IBKR meldet bis dahin `nan`, und `_opt` laesst das weg.
        """
        if self._konten is not None:
            if account not in self._pnl_konten and account != self._pnl_account:
                try:
                    self._ib.reqPnL(account)
                    self._pnl_konten.add(account)
                except Exception as exc:  # noqa: BLE001 - Kennzahl, kein Handel
                    log.warning(
                        "Could not subscribe to the daily P&L of %s (%s).",
                        mask_account(account),
                        exc,
                    )
                    return {}
        elif self._pnl_account != account:
            # T1-414: das Handelskonto kann im laufenden Betrieb wechseln. Das
            # alte Abo wuerde sonst bis zum Sitzungsende weiterlaufen.
            if self._pnl_account is not None:
                try:
                    self._ib.cancelPnL(self._pnl_account)
                except Exception as exc:  # noqa: BLE001 - Aufraeumen darf nicht kippen
                    log.debug("cancelPnL failed: %s", exc)
            try:
                self._ib.reqPnL(account)
                self._pnl_account = account
            except Exception as exc:
                log.warning(
                    "Could not subscribe to the daily P&L of the account "
                    "(%s: %s). The portfolio page shows it once it arrives.",
                    type(exc).__name__,
                    exc,
                )
                return {}
        try:
            eintraege = [p for p in self._ib.pnl(account) if p.account == account]
        except Exception:  # pragma: no cover - defensiv
            return {}
        if not eintraege:
            return {}
        out: dict[str, float] = {}
        for feld, schluessel in _PNL_FIELDS.items():
            wert = _opt(getattr(eintraege[0], feld, None))
            if wert is not None:
                out[schluessel] = wert
        return out

    def _log_fx(self, currency: str | None, fx: FxErgebnis) -> None:
        """Sag, ob aus diesem Depotwert eine Stueckzahl werden kann.

        Einmal je Sitzung, nicht je Herzschlag — dieselbe Ueberlegung wie beim
        Mehrkonten-Hinweis. Ein Konto in fremder Waehrung ohne Kurs ist ein
        Zustand, kein Ereignis, und eine Zeile je Minute waere Rauschen.
        """
        if currency is None or currency == PLATTFORM_WAEHRUNG:
            return
        if self._fx_logged:
            return
        self._fx_logged = True
        if fx.kurs is None:
            log.warning(
                "This account is denominated in %s and Ordertune could not "
                "determine an exchange rate: %s Position sizes stay blocked "
                "until it can — a wrong rate would misprice every order "
                "silently. Switch the calculation basis to a fixed base amount "
                "in USD to keep trading.",
                currency,
                fx.grund,
            )
        else:
            log.info("Account currency %s. %s", currency, fx.grund)


    def _positions(self) -> list[dict[str, Any]] | None:
        """T1-99 — der Depotbestand, aus der Quelle, die nicht schweigt.

        ## Zwei Wege, und der bisher benutzte ist der schwaechere

        IBKR liefert Positionen ueber zwei getrennte Kanaele:

          - `positions()`  — gespeist aus `reqPositions`. Symbol, Menge,
                             Einstand. Kommt frueh und zuverlaessig.
          - `portfolio()`  — gespeist aus dem Konto-Abo. Zusaetzlich Kurs,
                             Marktwert und unrealisiertes Ergebnis. Genau
                             dieses Abo lief am 2026-08-18 in einen
                             Zeitueberlauf, und `portfolio()` blieb leer.

        Bis 0.5.x las diese Methode ausschliesslich den zweiten. Das Ergebnis
        war eine leere Positionsliste bei vollem Depot — und die Plattform
        buchte daraufhin zwei Positionen als extern verkauft.

        Ab hier ist `positions()` die Wahrheit ueber Bestand und Menge;
        `portfolio()` reichert nur noch an und darf fehlen.

        ## Warum fehlende Anreicherung `None` ergibt und nicht 0

        Eine Null ist eine Aussage. Ein Marktwert von 0 fuer eine Position,
        die es gibt, waere schlicht falsch, und die Plattform zieht aus diesen
        Zahlen Schluesse. Der Vertrag laesst beide Felder ausdruecklich leer.
        """
        if not self._positions_known:
            return None

        # BUG-99-1 — auf das Handelskonto begrenzen.
        #
        # `portfolio()` wurde von `reqAccountUpdates` gespeist, und ib_insync
        # fragt das ausschliesslich fuer ein EINZELNES verwaltetes Konto an
        # (`connectAsync`: `if not account and len(accounts) == 1`).
        # `positions()` liefert dagegen alle Konten des Logins.
        #
        # Ohne diese Grenze summierte die Plattform bei einem Login mit mehreren
        # Konten die Mengen je Symbol — die gemeldete Brokerzahl waere groesser
        # als das, was das Handelskonto haelt, und `exitBudgetAllows` gaebe ein
        # zu grosses Budget frei. Am Ende steht die Leerposition auf einem
        # Long-Konto, gegen die T1-95 angetreten ist.
        account = self._trading_account()
        # ADV-12: im Block `fuer_konto` nie ueber alle Konten lesen.
        if account is None and self._fokus is not None:
            return None
        # Einmal je Sitzung. Der Heartbeat kommt jede Minute, und eine Warnung
        # je Schlag ist dasselbe Rauschen, das BUG-99-2 im Protokoll der
        # Plattform abgestellt hat — nur eine Ebene tiefer.
        if account is None and not self._multi_account_warned:
            self._multi_account_warned = True
            log.warning(
                "This login manages several accounts and Ordertune cannot tell "
                "which one it trades. Portfolio quantities are reported across "
                "all of them, which can overstate what any single account "
                "holds. Please report this."
            )

        # Anreicherung ueber die Kontraktkennung, nicht ueber das Symbol: bei
        # Optionen und mehreren Boersen ist das Symbol nicht eindeutig.
        enrichment: dict[int, PortfolioItem] = {}
        try:
            for item in self._portfolio_items(account):
                enrichment[item.contract.conId] = item
        except Exception as exc:  # pragma: no cover - defensiv
            log.debug("portfolio() unavailable for enrichment: %s", exc)

        rows: list[dict[str, Any]] = []
        for p in self._ib.positions(account) if account else self._ib.positions():
            extra = enrichment.get(p.contract.conId)
            rows.append(
                {
                    "symbol": p.contract.symbol,
                    "qty": float(p.position),
                    "avg_cost": float(p.avgCost),
                    # T1-107: an WELCHEM Konto diese Menge haengt.
                    #
                    # `Position` traegt das Konto als erstes Feld, und bis
                    # hierher wurde es gelesen und weggeworfen. Ohne diese
                    # Angabe ist eine Positionsliste nicht als die eines
                    # bestimmten Depots erkennbar — und wer zwischen zwei
                    # Konten wechselt, schickt zwei Listen, die sich nicht
                    # auseinanderhalten lassen.
                    #
                    # Zusammen mit der Kennung im Snapshot macht sie auch den
                    # Mehrkonten-Fall aus BUG-99-1 aufloesbar: statt Mengen
                    # ueber Konten hinweg zu summieren, laesst sich je Zeile
                    # zuordnen.
                    "account": p.account,
                    # T1-122: die Waehrung des Kontrakts, nicht die des Kontos.
                    # Sie entscheidet auf der Plattform, ob der Kurs neben einer
                    # Dollar-Spalte stehen darf — und sie kommt aus `positions()`
                    # und nicht aus der Anreicherung, damit sie auch dann da ist,
                    # wenn das Konto-Abo schweigt.
                    "currency": getattr(p.contract, "currency", None) or None,
                    "market_price": _opt(extra.marketPrice) if extra else None,
                    "market_value": _opt(extra.marketValue) if extra else None,
                    "unrealized_pnl": (
                        _opt(extra.unrealizedPNL) if extra else None
                    ),
                }
            )
        return rows

    def _portfolio_items(self, account: str | None) -> list[PortfolioItem]:
        """T1-421 — Portfolio-Zeilen nur des Handelskontos.

        ib_insync abonniert `reqAccountUpdates` beim Verbinden nur, wenn der
        Login genau ein Konto hat. Bei mehreren laeuft allein der Multi-Kanal,
        und der liefert Kontowerte, aber keine Portfolio-Zeilen: Kurs und
        Marktwert fehlten (Fall 2026-11-17, sechs Konten). Steht das
        Handelskonto fest, wird es deshalb einmal je Sitzung und Konto selbst
        abonniert. Ohne Konto bleibt es wie bisher.

        Gelesen wird nur das Handelskonto: haelt ein anderes Konto dasselbe
        Papier, gewaenne sonst dessen Zeile ueber die Kontraktkennung.
        """
        if account is None:
            return [] if self._fokus is not None else list(self._ib.portfolio())
        items = list(self._ib.portfolio(account))
        if self._portfolio_abo_konto == account:
            return items
        # ADV-12: TWS liefert Portfolio-Zeilen nur fuer EIN abonniertes Konto.
        # Bei mehreren Konten wuerden die Kurse der anderen still veralten;
        # deshalb wird beim Wechsel neu abonniert, auch wenn Zeilen da sind.
        if items and self._konten is None:
            return items
        self._portfolio_abo_konto = account
        try:
            self._ib.run(
                self._ib.reqAccountUpdatesAsync(account),
                timeout=ACCOUNT_VALUES_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 - Anreicherung darf die Positionen nicht kippen
            log.warning(
                "Asked TWS for prices and market values of account %s, but it "
                "did not answer (%s: %s). Positions are reported without them.",
                mask_account(account),
                type(exc).__name__,
                exc,
            )
        return list(self._ib.portfolio(account))

    def held_quantity(self, symbol: str) -> float | None:
        """T1-471 — gehaltene Menge eines Symbols im Handelskonto, aus TWS.

        None heisst: unbekannt (Positionen noch nicht geladen). Dann gilt eine
        Order nicht als verkleinernd und wird gegen die Notbremse geprueft.
        """
        zeilen = self._positions()
        if zeilen is None:
            return None
        return sum(
            float(z["qty"]) for z in zeilen if str(z.get("symbol")) == symbol
        )

    def reference_price(self, symbol: str) -> float | None:
        """T1-471 — ein Kurs aus TWS, unabhaengig vom Server.

        Zuerst der Kurs aus dem Konto-Abo (gehaltene Papiere), sonst ein
        Schnappschuss. Ohne Marktdaten bleibt es bei None; der Aufrufer nimmt
        dann den hoechsten Preis aus der Order selbst.
        """
        try:
            for item in self._portfolio_items(self._trading_account()):
                if getattr(item.contract, "symbol", None) == symbol:
                    preis = _opt(item.marketPrice)
                    if preis and preis > 0:
                        return preis
        except Exception as exc:  # noqa: BLE001 - nur eine Preisquelle von mehreren
            log.debug("portfolio price for %s unavailable: %s", symbol, exc)
        try:
            from .order_translator import make_contract

            tickers = self._ib.run(
                self._ib.reqTickersAsync(make_contract(symbol)),
                timeout=REFERENCE_PRICE_TIMEOUT_S,
            )
            for t in tickers or []:
                for roh in (t.marketPrice(), t.last, t.close):
                    preis = _opt(roh)
                    if preis and preis > 0:
                        return preis
        except Exception as exc:  # noqa: BLE001 - ohne Kurs entscheidet der Aufrufer
            log.info("No TWS price for %s (%s: %s).", symbol, type(exc).__name__, exc)
        return None

    def trading_account(self) -> str | None:
        """T1-119 — die Kennung des Depots, mit dem diese Sitzung verbunden ist.

        Duenner Aufsatz auf `_trading_account`, damit der Abgleich sie lesen
        kann, ohne an einem privaten Namen zu haengen. Dieselbe Quelle wie im
        Herzschlag: was die Plattform als `bridge_last_account_id` fuehrt, ist
        genau dieser Wert.
        """
        return self._trading_account()

    def managed_accounts(self) -> list[str] | None:
        """ALLE Konten unter diesem Login — T1-276.

        ## Was hier anders ist als in `_trading_account`

        `_trading_account` unten beantwortet „wo wird gehandelt" und gibt bei
        mehreren Konten ausdruecklich `None` zurueck: raten waere ein stiller
        Faktor auf jede Bestandszahl. Diese Haltung bleibt unveraendert, und
        diese Methode aendert an ihr nichts.

        Sie beantwortet eine ANDERE Frage: was haengt unter dem Login? Bis T1-276
        wurde dieselbe Liste geholt, auf ein Ja/Nein reduziert und weggeworfen.
        Dass die Bridge nicht raten soll, begruendet nur, **nicht zu entscheiden**
        — nicht, **nichts zu sagen**.

        `None` heisst „nicht erhoben" (keine Verbindung, oder die Abfrage warf).
        Eine leere Liste heisst „der Login verwaltet keines" und ist eine
        Aussage. Die Plattform unterscheidet beides, also darf diese Stelle es
        nicht zusammenfalten.

        **Keine Nebenwirkung auf die Mengenrechnung.** Der Aufrufer darf aus
        dieser Liste NICHT schliessen, dass Positionen oder Kontowerte jetzt
        ueber alle Konten gelesen werden duerfen — die Grenze aus BUG-99-1 haengt
        weiterhin an `_trading_account()`.
        """
        try:
            konten = [a for a in self._ib.managedAccounts() if a]
        except Exception:  # pragma: no cover - defensiv, wie unten
            return None
        # QA-Befund B1 (T1-276): eine LEERE Liste ist „noch nicht geliefert",
        # nicht „keine Konten".
        #
        # `ib_insync` fuellt `managedAccounts()` erst, wenn die Antwort des
        # Brokers eintrifft, und der Handschlag liegt im Startlauf unmittelbar
        # hinter `connect()` — genau dort ist das Rennen. Ein angemeldetes Login
        # hat **immer** mindestens ein Konto; eine leere Liste kann also nie eine
        # wahre Aussage ueber den Bestand sein.
        #
        # `[]` hier durchzulassen hiesse: die Plattform speichert „gemeldet, und
        # es sind keine", die Flaeche sagt es dem Admin, und der naechste
        # Herzschlag schreibt ein `0 → 3` ins Pruefprotokoll — ein Depotzuwachs,
        # den es nie gab, mit gesetzlicher Aufbewahrungsfrist.
        #
        # Dieselbe Unterscheidung wie `_positions_known` fuer die Positionen und
        # wie `_trading_account()` vier Zeilen tiefer, das `[]` bereits als
        # `None` liest. Dass dieselbe Datei dieselbe Eingabe zweimal verschieden
        # gelesen hat, war der Befund.
        return konten or None

    def set_trading_accounts(self, konten: tuple[str, ...] | None) -> None:
        """ADV-12 — die Kontenliste eines Bridge-Logins aus der Heartbeat-Antwort."""
        if konten != self._konten:
            log.info(
                "Accounts cleared by Ordertune: %s",
                ", ".join(mask_account(k) for k in konten) if konten else "none",
            )
        self._konten = konten

    def mehrkonten(self) -> tuple[str, ...] | None:
        """ADV-12 — die freigegebenen Konten, oder `None` ohne Bridge-Login."""
        return self._konten

    @contextmanager
    def fuer_konto(self, konto: str) -> Iterator[None]:
        """ADV-12 — lesen und handeln fuer genau dieses Konto.

        Innerhalb des Blocks antworten `trading_account`, `account_snapshot`,
        `get_live_equity`, `held_quantity` und `reference_price` fuer dieses
        Konto, als waere es das einzige. Ein Konto, das die Plattform nicht
        freigegeben hat, ergibt `None` (fail-closed).
        """
        vorher = self._fokus
        self.fokus_setzen(konto)
        try:
            yield
        finally:
            self.fokus_setzen(vorher)

    def fokus_setzen(self, konto: str | None) -> None:
        """ADV-12 — wie `fuer_konto`, fuer Schleifen, die ein `with` nicht fassen.

        Wer setzt, loest auch wieder (`None`), in einem `finally`.
        """
        self._fokus = konto

    def set_trading_account(self, konto: str | None) -> None:
        """T1-414 — die Vorgabe der Plattform aus der Heartbeat-Antwort."""
        if konto != self._vorgabe_konto:
            log.info(
                "Trading account from Ordertune: %s",
                mask_account(konto) if konto else "none",
            )
        self._vorgabe_konto = konto

    def _trading_account(self) -> str | None:
        """Das eine Konto, auf dem gehandelt wird — oder `None` bei mehreren.

        Dieselbe Regel wie in ib_insync selbst: bei genau einem verwalteten
        Konto ist es dieses, sonst laesst sich die Frage nicht entscheiden.
        Nicht zu entscheiden ist hier die ehrlichere Antwort als das erste zu
        nehmen — eine falsche Kontowahl waere ein stiller Faktor auf jede
        Bestandszahl, und niemand saehe es an den Zahlen. Dieselbe Ueberlegung
        wie bei der Waehrungsaufloesung in T1-85.
        """
        try:
            accounts = [a for a in self._ib.managedAccounts() if a]
        except Exception:  # pragma: no cover - defensiv
            return None
        # ADV-12: im Block `fuer_konto` gilt nur dieses Konto, und nur wenn die
        # Plattform es freigegeben hat und TWS es nennt.
        if self._fokus is not None:
            frei = self._konten is not None and self._fokus in self._konten
            return self._fokus if frei and self._fokus in accounts else None
        # T1-414: die Vorgabe der Plattform, wenn sie im Login steht.
        fehlt = bool(self._vorgabe_konto) and self._vorgabe_konto not in accounts
        if fehlt and self._vorgabe_gewarnt != self._vorgabe_konto:
            log.warning(
                "Ordertune trades in account %s, but this IBKR login does "
                "not include it. Log in to that account in TWS, or choose "
                "another one in Ordertune under Settings › Broker.",
                mask_account(self._vorgabe_konto),
            )
            self._vorgabe_gewarnt = self._vorgabe_konto
        return waehle_handelskonto(accounts, self._vorgabe_konto)

    def _log_account_currency(
        self,
        acct_values: list[AccountValue],
        currency: str | None,
        equity: float,
    ) -> None:
        """Sag, was da war — vier Lagen, die sehr Verschiedenes bedeuten.

          - keine Kontowerte           → die Subskription hat noch nicht geliefert
          - Waehrung nicht eindeutig   → mehrere Segmente, keine Entscheidung
          - Waehrung nicht USD         → das Konto laeuft in fremder Waehrung
          - USD und Depotwert 0        → das Konto ist wirklich leer

        Ein blosses "equity is 0" kann sie nicht auseinanderhalten, und der
        Nutzer sieht in allen vier Faellen eine gesunde Verbindung.
        """
        if not acct_values:
            log.warning(
                "No account values received from TWS yet. The account "
                "subscription may not have delivered; Ordertune cannot size "
                "any order until it does. The Bridge asks TWS again every "
                "%.0f seconds.",
                ACCOUNT_RESUBSCRIBE_INTERVAL_S,
            )
            return

        if currency is None:
            seen = sorted(
                {
                    v.currency.upper()
                    for v in acct_values
                    if v.tag == "NetLiquidation" and v.currency
                }
            )
            log.warning(
                "Could not determine the account currency unambiguously. "
                "NetLiquidation is reported for: %s. Ordertune will block "
                "order sizing rather than guess. Please report this.",
                ", ".join(seen) if seen else "nothing",
            )
            return

        if currency != "USD":
            log.warning(
                "This account is denominated in %s, not USD. The value is "
                "reported to Ordertune as %s %.2f. Ordertune sizes positions "
                "against USD entry prices and does not convert yet, so order "
                "sizing stays blocked in full-equity mode. A fixed base "
                "amount in USD works in the meantime.",
                currency,
                currency,
                equity,
            )
            return

        if equity == 0.0:
            log.warning(
                "NetLiquidation in USD is 0. If the account is funded, check "
                "that TWS is logged in to the intended account."
            )

    def get_live_equity(self) -> float:
        """Depotwert in USD fuer den Sizing-Abgleich — sonst 0.

        T1-85: der Abgleich haelt die serverseitig gerechnete Menge gegen eine
        hier neu gerechnete. Beide Rechnungen teilen durch einen Einstiegspreis
        in USD. Ein Depotwert in EUR wuerde die Gegenrechnung um den Wechselkurs
        verschieben und die Order als `sizing_drift` ablehnen — mit einer
        Begruendung, die nach einem Mengenfehler klingt und in Wahrheit ein
        Einheitenfehler waere.

        Bis T1-252 stand hier deshalb 0 bei fremder Waehrung: der Aufrufer
        ueberspringt den Abgleich (`live_equity > 0`) statt falsch zu urteilen.
        Die Begruendung endete mit dem Satz *„und in `full_equity` laesst die
        Plattform es gar nicht erst bis hierher kommen"*.

        **Dieser Satz ist seit T1-252 falsch.** Die Plattform rechnet jetzt um
        und laesst ein EUR-Konto in `full_equity` handeln — und damit war der
        Abgleich fuer genau die Konten abgeschaltet, die der Vorgang
        freischaltet. Der Riegel gegen einen veralteten serverseitigen
        Depotwert haette dort dauerhaft gefehlt, ohne dass es jemandem auffiele.

        Jetzt wird umgerechnet, mit demselben gedrehten Kurs, den auch der
        Herzschlag traegt. Laesst er sich nicht bilden, bleibt es bei 0 — dann
        laesst die Plattform ohnehin nichts durch, und die alte Begruendung
        gilt unveraendert.
        """
        acct_values = self._account_values(self._trading_account())
        waehrung = resolve_account_currency(acct_values)
        if waehrung is None:
            return 0.0

        betrag = 0.0
        for v in acct_values:
            if v.tag == "NetLiquidation" and v.currency.upper() == waehrung:
                betrag = float(v.value)
                break
        if betrag <= 0.0:
            return 0.0

        if waehrung == PLATTFORM_WAEHRUNG:
            return betrag

        fx = loese_kurs_auf(acct_values, waehrung)
        if fx.kurs is None:
            return 0.0
        return betrag * fx.kurs

    def place_order(self, contract: Contract, order: Order) -> Any:
        """Submit an order via ib_insync. Returns Trade object."""
        trade = self._ib.placeOrder(contract, order)
        return trade

    def cancel_order(self, order: Order) -> None:
        """T1-88c — Storno an IBKR schicken.

        Meldet NICHTS zurueck. Ob aus der Anfrage eine Stornierung wird,
        entscheidet IBKR, und die Antwort kommt als Zustandsereignis — dort,
        wo `cancel_is_genuine` sie prueft. Diese Methode hier einen Erfolg
        behaupten zu lassen waere derselbe Fehler wie der Phantom-Storno aus
        T1-88b, nur mit umgekehrtem Vorzeichen.

        T1-96 — Berichtigung: bis hierher stand hier "als Zustandsereignis mit
        Fehlercode 202". Das stimmt nicht. ib_insync fuehrt 202 unter den
        Warnungen (wrapper.py:1097) und haengt Warnungen keinen
        Protokolleintrag an den Auftrag. In `trade.log` steht die Bestaetigung
        als gewoehnlicher Zustandswechsel mit `errorCode = 0`; die 202 kommt
        ausschliesslich ueber `errorEvent` (siehe `subscribe_error_callback`).
        `cancel_is_genuine` traegt trotzdem, weil die 0 genau das bedeutet,
        worauf es ankommt: IBKR hat den Zustand gesetzt, nicht ib_insync.
        Storno und Verfall trennt sie NICHT — am 2026-08-14 nach
        Handelsschluss gemessen, beide senden dieselbe Warnung 202 mit
        leerem Grund. Diese Unterscheidung faellt seit T1-96 B-1 auf der
        Plattform, ueber den Zeitpunkt gegen den Sitzungsschluss.
        """
        self._ib.cancelOrder(order)

    def all_open_trades(self) -> list[Any]:
        """T1-94-Sonde: alle offenen Auftraege, ueber alle Clients hinweg.

        Dasselbe wie `open_trades`, nur mit anderem Zweck — dort geht es um
        unsere eigenen nach einem Neustart, hier um die Frage, ob fremde
        ueberhaupt sichtbar sind. Als eigene Methode, damit die Absicht am
        Aufrufer ablesbar bleibt.
        """
        return list(self._ib.reqAllOpenOrders())

    def completed_trades(self, api_only: bool = False) -> list[Any]:
        """T1-94-Sonde: abgeschlossene Auftraege des laufenden Tages.

        `api_only=False` schliesst die von Hand in TWS gestellten ausdruecklich
        ein — so steht es im Parameter von ib_insync. IBKR haelt nur den
        laufenden Tag vor.
        """
        return list(self._ib.reqCompletedOrders(apiOnly=api_only))

    def executions(self) -> list[Any]:
        """T1-94-Sonde: die Ausfuehrungen des laufenden Tages.

        Loest den Abruf aus. Die Gebuehr steht danach noch NICHT daran — sie
        kommt als eigenes Ereignis hinterher. Dafuer `fills()`.
        """
        return list(self._ib.reqExecutions())

    def executions_since(self, since: Any) -> list[Any]:
        """T1-191-Sonde: Ausfuehrungen AB einem Zeitpunkt erfragen.

        ## Wofuer

        `reqCompletedOrders` und `ib.fills()` halten nach allem, was dieser
        Client bisher annimmt, nur den laufenden Tag vor. Ob `reqExecutions`
        MIT einem `ExecutionFilter` weiter zurueckreicht, ist nie gemessen
        worden — und an dieser Frage haengt, ob T1-191 eine verlorene Fuellung
        exakt zuordnen kann oder sie aus dem Depotbestand herleiten muss.

        `since` ist IBKRs Format `yyyymmdd hh:mm:ss`. Die Methode gibt
        zurueck, was kommt; sie deutet nichts. **Es geht nichts hinaus.**
        """
        from ib_insync import ExecutionFilter  # lokal: nur die Sonde braucht ihn

        return list(self._ib.reqExecutions(ExecutionFilter(time=str(since))))

    def fills(self) -> list[Any]:
        """Die Ausfuehrungen aus dem Speicher von ib_insync, mit Gebuehr.

        `wrapper.commissionReport` schreibt die Gebuehr nachtraeglich in
        dasselbe Fill-Objekt (`dataclassUpdate(fill.commissionReport, ...)`).
        Wer direkt nach `reqExecutions()` liest, sieht deshalb den Feld-Default
        0.0 und haelt ihn fuer eine Messung.
        """
        return list(self._ib.fills())

    def open_trades(self) -> list[Any]:
        """Alle bei IBKR offenen Auftraege, frisch erfragt.

        `reqAllOpenOrders` fragt TWS, statt einen lokalen Zwischenspeicher zu
        lesen — nach einem Neustart der Bridge ist der leer, und genau dann
        wird diese Methode gebraucht.
        """
        return list(self._ib.reqAllOpenOrders())

    def subscribe_order_status_callback(self, cb: Any) -> None:
        """Meldet Zustandsaenderungen von Auftraegen. Ein Argument: der Auftrag.

        ## Warum hier NICHT auch `execDetailsEvent` haengt

        Bis 0.4.1 stand hier zusaetzlich `self._ib.execDetailsEvent += cb`, und
        das hat nie funktioniert: `execDetailsEvent` emittiert `(trade, fill)`,
        der Rueckruf nimmt ein Argument. eventkit faengt den TypeError ab und
        schreibt ihn samt Traceback ins Protokoll — bei **jeder** Ausfuehrung,
        seit es diese Zeile gibt.

        Der naheliegende Fix waere, den Rueckruf `*args` nehmen zu lassen. Das
        waere schlimmer als der Fehler, den er behebt:

        `execDetails` trifft ein, sobald die Ausfuehrung vorliegt — die
        Gebuehrenabrechnung kommt als eigenes, spaeteres Ereignis. Der Rueckruf
        wuerde also `filled` melden, waehrend `_sum_commission` noch nichts
        findet, und die spaetere `orderStatus`-Meldung mit derselben Aussage
        faellt in `should_report` heraus. Ergebnis: die Gebuehr, an der die
        Kostenbasis aus T1-78 haengt, ginge dauerhaft verloren.

        `orderStatusEvent` allein traegt ohnehin alles: ib_insync vergleicht
        dort den gesamten Auftragszustand, eine geaenderte Fuellmenge loest also
        ein Ereignis aus. Genau darueber sind alle Ausfuehrungen bisher
        gemeldet worden — der zweite Weg war seit jeher tot.
        """
        self._ib.orderStatusEvent += cb  # type: ignore[operator]

    def sleep(self, seconds: float) -> None:
        """ib_insync-native sleep that keeps event-loop running."""
        self._ib.sleep(seconds)

    @staticmethod
    def now_minus_days(days: int) -> str:
        """Ein Zeitpunkt in IBKRs ALTEM Filterformat `yyyymmdd hh:mm:ss`.

        Hier stand: „Lokalzeit ohne Zonenangabe, weil `ExecutionFilter.time`
        genau das erwartet — eine Zone anzuhaengen laesst den Filter
        stillschweigend ins Leere laufen."

        **Das war eine Annahme, und sie ist widerlegt.** Der erste Lauf der
        Sonde am 2026-09-19 hat darauf geantwortet:

            Warning 2174: Sie haben eine Anfrage mit Datum-Zeit-Attributen
            ohne explizite Zeitzone uebermittelt. Bitte verwenden Sie das
            Format yyyymmdd-hh:mm:ss in UTC ... Die Funktion, die eine
            implizite Zeitzone erlaubt, wird in der naechsten API-Version
            entfernt.

        Danach kamen null Ausfuehrungen. Ein leeres Ergebnis auf eine
        bemaengelte Anfrage beweist nichts — es ist nicht zu unterscheiden, ob
        der Abruf nicht ueber den Tag hinausreicht oder ob IBKR den Filter gar
        nicht erst gelesen hat.

        Die Form bleibt stehen, damit die Sonde beide nebeneinander stellen
        kann. Nur sie benutzt das.
        """
        from datetime import datetime, timedelta

        return (datetime.now() - timedelta(days=days)).strftime("%Y%m%d %H:%M:%S")

    @staticmethod
    def utc_minus_days(days: int) -> str:
        """Derselbe Zeitpunkt in der Form, die IBKR in Warnung 2174 verlangt.

        `yyyymmdd-hh:mm:ss` in UTC — Bindestrich statt Leerzeichen, und keine
        Ortszeit. Das ist die Form, die die naechste API-Version als einzige
        behalten wird.

        Sie steht neben `now_minus_days`, nicht an deren Stelle: erst wenn
        BEIDE im selben Lauf dasselbe leere Ergebnis liefern, ist belegt, dass
        `reqExecutions` nicht ueber den laufenden Tag hinausreicht. Liefert nur
        diese hier etwas, lag es am Format.
        """
        from datetime import datetime, timedelta, timezone

        zeitpunkt = datetime.now(timezone.utc) - timedelta(days=days)
        return zeitpunkt.strftime("%Y%m%d-%H:%M:%S")
