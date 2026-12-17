"""ordertune-bridge-ibkr Entry-Point.

Startup:
  1. Load bridge.env
  2. Setup logging
  3. Update-check
  4. Compute hardware-fingerprint
  5. Connect to IBKR TWS/Gateway
  6. Handshake against Ordertune server
  7. Run one loop on THIS thread: heartbeat (60s) + pending-poll (5s market
     / 60s off), until SIGINT/SIGTERM

## Warum eine Schleife und kein Zeitgeber (T1-88)

Bis 0.3.0 liefen Heartbeat und Auftragsabruf in einem `BackgroundScheduler`,
also in Arbeiter-Threads. `ib_insync` haengt aber an einer asyncio-Schleife,
und die gehoert dem Thread, der sie startet — hier dem Hauptthread. Ein
Auftrag aus einem Arbeiter-Thread findet sie nicht:

    [ERROR] submit failed for dispatch 11b415a3-...:
    There is no current event loop in thread 'ThreadPoolExecutor-0_0'.

Aufgefallen ist es erst am 2026-08-13, beim allerersten echten Absenden. Der
Heartbeat war die ganze Zeit gruen, weil `accountValues()` und `portfolio()`
nur zwischengespeicherten Zustand lesen und die Schleife gar nicht anfassen;
das Abholen offener Auftraege ist reines HTTP. **Nur das Absenden** fasst
IBKR wirklich an — und genau dieser eine Weg war nie gegangen worden.

Es ist deshalb kein Fehler, den man an der Absendestelle repariert. Solange
IBKR-Arbeit ueberhaupt in fremden Threads stattfinden kann, entsteht er beim
naechsten Aufruf wieder. Die Schleife hier ist die Bauweise, die `ib_insync`
vorsieht: ein Thread, eine Schleife, alle Broker-Aufrufe darin.

Der Preis ist bekannt und klein: die HTTP-Aufrufe halten die Schleife kurz an,
in dieser Zeit werden Rueckmeldungen von IBKR nicht verarbeitet. Sie gehen
nicht verloren — sie warten im Socket und kommen beim naechsten `sleep()`.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from . import __version__, console, failures, order_vocabulary, port_probe
from .api_client import OrdertuneApiClient, RateLimited, snapshot_body
from . import order_details, paths, trade_reports
from .capabilities import IBKR_CAPABILITIES
from .config import load_config
from .local_limits import (
    hoechster_preis,
    GRUND_PRAEFIX as LOCAL_LIMIT_PRAEFIX,
    LocalLimits,
    Urteil,
    pruefe_orderwert,
    pruefe_tagesgrenze,
    tagesbeginn_utc,
    zaehlt_zur_tagesgrenze,
)
from .fingerprint import compute_fingerprint
from .ibkr_client import IbkrClient
from .external_executions import (
    external_execution_bodies,
    order_types_by_perm_id,
)
from .logging_setup import setup_logging
from . import windows_ui
from .pair_console import pair_requested, run_pairing
from .probe import probe_requested, run_probe
from .submitted_store import SubmittedStore
from .trade_report_store import TradeReportStore
from .masking import mask_account
from .trading_account import (
    ACCOUNT_MISMATCH,
    ZIEL_ABWEISEN,
    ZIEL_WARTEN,
    pruefe_zielkonto,
    pruefe_zielkonto_mehrere,
)
from .order_reconcile import (
    als_utc,
    fills_by_dispatch,
    UnresolvedDispatch,
    reconcile_open_dispatches,
)
from .order_translator import (
    apply_bracket_transmit_flags,
    make_contract,
    translate_intent,
)
from .order_vocabulary import (
    GENUINE_CANCEL_CODES,
    IBKR_TO_WIRE_STATUS,
    KNOWN_WARNING_CODES,
    LIVE_WIRE_STATES,
    REJECTION_CODES,
    WARNING_CODE_MAX,
    WARNING_CODE_MIN,
    cancel_reason_of,
    explicit_rejection_of,
    is_warning_code,
    rejection_reason_of,
)
from .position_sizing import sizing_drift_message
from .update_check import emit_update_warning_if_any

log = logging.getLogger(__name__)

# ── NYSE-Marktzeiten in America/New_York (DST-aware). ─────────────────
# 30-Min-Puffer vor Open (09:00 ET) + 30-Min-Puffer nach Close (16:30 ET)
NYSE_TZ = ZoneInfo("America/New_York")
NYSE_POLL_START = dt_time(9, 0)   # 30 Min vor Open
NYSE_POLL_END = dt_time(16, 30)   # 30 Min nach Close


HEARTBEAT_INTERVAL_S = 60.0
PENDING_INTERVAL_MARKET_S = 5.0
PENDING_INTERVAL_OFF_S = 60.0

# T1-207 — hier standen `RECONCILE_LOOKBACK_DAYS` und
# `DEEP_RECONCILE_WINDOW_S` aus T1-203.
#
# Beide sind weg, weil der Abruf weg ist, den sie steuerten: `reqExecutions`
# verlaesst den laufenden Tag auch MIT Zeitfilter nicht. Am 2026-09-22 mit
# `probe.py` gemessen — fuenf Fuellungen vom 18.09. lagen im Fenster, die Sonde
# bekam null zurueck. Die Sonde behaelt ihre eigene Spanne; sie misst ja genau
# diese Grenze.
#
# Was ueber den Tageswechsel reicht, liest jetzt `trade_reports` aus dem Archiv,
# das die TWS selbst schreibt.

# Wie viele unbrauchbare Zeilen aus einer Berichtsdatei einzeln ins Protokoll
# kommen. Eine Datei, die durchgehend nicht passt, soll den Befund nennen und
# nicht das Protokoll fuellen.
MAX_QUARANTAENE_ZEILEN = 20

# Wie fein die Schleife tickt. Klein genug, dass ein 5-Sekunden-Abruf nicht
# merklich spaeter kommt; gross genug, dass Leerlauf nichts kostet. Waehrend
# dieses Aufrufs laeuft die ib_insync-Schleife — das ist der Moment, in dem
# Rueckmeldungen von IBKR verarbeitet werden.
LOOP_TICK_S = 0.25


def is_us_market_hours(now_utc: datetime | None = None) -> bool:
    now = now_utc or datetime.now(timezone.utc)
    ny = now.astimezone(NYSE_TZ)
    if ny.weekday() >= 5:  # Sa/So
        return False
    t = ny.time()
    return NYSE_POLL_START <= t <= NYSE_POLL_END


# Thread-safe mapping ib_order_id → dispatch_id für Order-Status-Callbacks.
# `_handle_pending` (Scheduler-Thread) writes; `on_status` (ib_insync
# event-thread) reads. Lock schützt gegen Race während parallel-submits.
_DISPATCH_MAP_LOCK = threading.Lock()

# T1-88c — die Rueckrichtung: dispatch_id → Trade.
#
# Fuer eine Zustandsmeldung genuegt `orderId → dispatch_id`. Ein Storno
# braucht das Gegenteil: zu einer dispatch_id den Auftrag, den man IBKR
# hinhalten kann. Beide Ablagen stehen unter demselben Schloss, damit sie
# nicht auseinanderlaufen.
_TRADES_BY_DISPATCH: dict[str, Any] = {}

# Praefix, mit dem jeder Auftrag seine dispatch_id bei IBKR hinterlegt
# (`orderRef = "ot-<dispatchId>"`). Bis T1-88c wurde er gesetzt und nie
# gelesen — dabei ist er die einzige Angabe, die einen Neustart der Bridge
# ueberlebt: `orderId` ist sitzungsgebunden, die Ablagen oben sind fluechtig.
from .order_reference import (  # noqa: F401  (Weiterverwendung durch Importeure)
    MAX_OPEN_ORDERS_REPORTED,
    ORDER_REF_PREFIX,
    build_order_ref,
    dispatch_id_from_order_ref,
    wire_open_orders,
)


def register_trade(
    dispatch_id_map: dict[int, str], dispatch_id: str, trade: Any
) -> None:
    """Haelt einen Auftrag in beiden Richtungen fest."""
    order_id = int(getattr(trade.order, "orderId", 0) or 0)
    with _DISPATCH_MAP_LOCK:
        if order_id:
            dispatch_id_map[order_id] = dispatch_id
        _TRADES_BY_DISPATCH[dispatch_id] = trade


def trade_for_dispatch(dispatch_id: str) -> Any | None:
    with _DISPATCH_MAP_LOCK:
        return _TRADES_BY_DISPATCH.get(dispatch_id)


def rebuild_dispatch_map(ibkr: Any, dispatch_id_map: dict[int, str]) -> int:
    """T1-88c — die Zuordnung nach einem Neustart wiederherstellen.

    ## Warum das vor dem Stornoweg kommt und nicht danach

    Beide Ablagen leben im Arbeitsspeicher. Startet die Bridge neu — und sie
    startet neu, weil IBKR TWS taeglich gegen 05:00 MEZ abmeldet —, ist jeder
    vorher abgesendete Auftrag unauffindbar. Ohne diesen Wiederaufbau koennte
    ein Storno den Auftrag nicht finden und muesste antworten: „nicht
    gefunden". Genau die Sorte Antwort, aus der der Phantom-Storno entstanden
    ist.

    Der Vermerk `ot-<dispatchId>` steht seit T1-56 an jedem Auftrag und wurde
    nie zurueckgelesen. Er ist die einzige Angabe, die IBKR fuer uns aufbewahrt.
    """
    try:
        trades = ibkr.open_trades()
    except Exception as exc:
        log.error(
            "Could not query open orders: %s. A cancel might not find an order "
            "that was submitted before this restart.",
            exc,
        )
        return 0

    wiederhergestellt = 0
    for trade in trades:
        dispatch_id = dispatch_id_from_order_ref(
            getattr(getattr(trade, "order", None), "orderRef", None)
        )
        if not dispatch_id:
            continue
        register_trade(dispatch_id_map, dispatch_id, trade)
        wiederhergestellt += 1

    if wiederhergestellt:
        log.info(
            "Re-mapped %d open orders via their order reference.",
            wiederhergestellt,
        )
    else:
        log.info("No open orders of ours at IBKR.")
    return wiederhergestellt

# T1-88b F3 — was zu einem Dispatch bereits als Endzustand gemeldet wurde.
#
# Frueher eine Menge von dispatch_ids: einmal drin, nie wieder gemeldet. Das
# war als Schutz gegen doppelte Meldungen gedacht und wurde am 2026-08-13 zur
# Falle. Die Kette: ib_insync erklaert einen lebenden Auftrag faelschlich fuer
# storniert, die Bridge meldet `cancelled` und traegt den Dispatch ein — und
# eine SPAETERE echte Ausfuehrung waere danach unmeldbar gewesen. Die Position
# entstuende im Depot, kaeme nie in die Buecher, und der Modell-Ausstieg wuerde
# sie nie anfassen.
#
# Jetzt merkt sich die Ablage, WAS gemeldet wurde, und eine Ausfuehrung darf
# eine Stornierung ueberschreiben. Andersherum nicht: was gefuellt ist, bleibt
# gefuellt.
_LAST_REPORTED: dict[str, str] = {}

# T1-103 H — Auftraege, die bei IBKR liegen, deren Bestaetigung die Plattform
# aber nicht erreicht hat. dispatch_id → IBKR-Auftragsnummer. Wird beim
# naechsten Abruf nachgeholt; ueberlebt bewusst nur die Sitzung, denn nach
# einem Neustart liefert `rebuild_dispatch_map` die Nummer aus dem Vermerk am
# Auftrag selbst.
_ACK_PENDING: dict[str, int] = {}
_ACK_LOCK = threading.Lock()

# Rangfolge der Endzustaende. Ein Endzustand darf einen bereits gemeldeten nur
# ersetzen, wenn er hoeher steht. Eine Ausfuehrung ist die staerkste Aussage,
# die es gibt: sie ist am Konto passiert und laesst sich nicht widerrufen.
# T1-98 / BUG-98-1: `unknown` steht mit Rang 0 UNTER allem anderen.
#
# Ohne Eintrag hier fiel es aus der Rangfolge heraus, und `should_report`
# liess es jeden bereits gemeldeten Endzustand ueberschreiben — eine
# bestaetigte Stornierung waere durch ein "wir wissen es nicht" ersetzt
# worden. Genau die Richtung, gegen die die Rangfolge nach dem 2026-08-13
# ueberhaupt eingefuehrt wurde: was belegt ist, bleibt belegt.
#
# Umgekehrt gilt weiter: eine spaetere Ausfuehrung darf ein `unknown`
# ueberschreiben. Sie ist am Konto passiert.
# ── T1-137: `rejected` steht UEBER `cancelled`, nicht daneben ────────────────
#
# Beide standen auf Rang 1, und die Regel darunter verwirft alles, was nicht
# ECHT hoeher steht (`<=`). Eine Korrektur von `cancelled` auf `rejected` kam
# damit nie an — sie war dieselbe Stufe und galt als „keine neue Aussage".
#
# Am 2026-08-31 war genau das der zweite Riegel vor der richtigen Auskunft: der
# Abgleichslauf hatte `cancelled` bereits gemeldet, und selbst ein Weg, der die
# Ablehnung danach korrekt erkannt haette, waere hier verworfen worden.
#
# Die Richtung ist asymmetrisch und soll es sein. `rejected` ist die genauere
# Aussage ueber dasselbe Ereignis: beide sagen „nicht ausgefuehrt", aber nur
# `rejected` sagt, dass der Broker abgelehnt hat. Umgekehrt bleibt es gesperrt
# — ein `cancelled` darf eine belegte Ablehnung nicht ueberschreiben, das waere
# Verlust von Information. Vor T1-137 war das ebenfalls gesperrt (1 <= 1), die
# Aenderung nimmt also nichts zurueck.
#
# Die Abstaende zu `partial` und `filled` bleiben erhalten; sie sind nur
# hochgerueckt, damit `rejected` dazwischenpasst.
_TERMINAL_RANK = {
    "unknown": 0,
    "expired": 1,
    "cancelled": 1,
    "rejected": 2,
    "partial": 3,
    "filled": 4,
}


def should_report(dispatch_id: str, mapped: str) -> bool:
    """Ist dieser Zustand eine neue Aussage, die gemeldet werden muss?

    Vier Regeln, jede aus einem konkreten Schaden hergeleitet:

    1. Derselbe Zustand zweimal ist keine neue Aussage — spart den Rueckweg.
    2. Nach einer Ausfuehrung ist Schluss. Sie ist am Konto passiert.
    3. Ein Endzustand ersetzt einen anderen nur nach Rang. Damit darf eine
       Ausfuehrung eine gemeldete Stornierung ueberschreiben — der Fall, der am
       2026-08-13 eine Position unsichtbar gemacht haette — aber nicht umgekehrt.
    4. Alles andere ist ein Fortschritt und wird gemeldet. Insbesondere darf
       ein lebender Zustand eine faelschlich gemeldete Stornierung widerrufen.

    Oeffentlich und ohne Broker-Bezug, damit die Zusicherungen die Rangfolge
    ohne TWS pruefen koennen.
    """
    with _REPORTED_LOCK:
        vorher = _LAST_REPORTED.get(dispatch_id)
        if vorher == mapped:
            return False
        if vorher == "filled":
            return False
        if vorher in _TERMINAL_RANK and mapped in _TERMINAL_RANK:
            if _TERMINAL_RANK[mapped] <= _TERMINAL_RANK[vorher]:
                return False
        _LAST_REPORTED[dispatch_id] = mapped
        return True

def _vorher_gemeldet(dispatch_id: str) -> str | None:
    """T1-499 — was vor `should_report` als gemeldet galt."""
    with _REPORTED_LOCK:
        return _LAST_REPORTED.get(dispatch_id)


def _meldung_zuruecknehmen(
    dispatch_id: str, gemeldet: str, vorher: str | None
) -> None:
    """T1-499 — eine Meldung, die die Plattform nicht erreicht hat.

    `should_report` merkt sich den Zustand, BEVOR er gesendet wird. Scheitert
    das Senden, galt er trotzdem als gemeldet, und derselbe Zustand kam nie
    wieder durch: am 2026-12-09 blieben so rund 20 Zustandsmeldungen eines
    Abgleichs nach einem 429 dauerhaft aus. Hier wird der Stand von davor
    wiederhergestellt, damit der naechste Takt die Meldung nachholt.

    Nur wenn in der Zwischenzeit niemand etwas anderes gemeldet hat: ein
    Ereignis, das parallel durchkam, ist die neuere Aussage und bleibt stehen.
    """
    with _REPORTED_LOCK:
        if _LAST_REPORTED.get(dispatch_id) != gemeldet:
            return
        if vorher is None:
            _LAST_REPORTED.pop(dispatch_id, None)
        else:
            _LAST_REPORTED[dispatch_id] = vorher


# T1-499 — hoechstens so viele Zustandsmeldungen je Abgleichsrunde.
#
# Der Abgleich laeuft im Minutentakt. Was ueber die Grenze hinausgeht, ist
# nicht verloren: es gilt nicht als gemeldet und kommt in der naechsten Runde
# dran. So bleibt ein Abgleich nach einem grossen Release all weit unter der
# Ratenbegrenzung der Plattform, und Poll und Herzschlag behalten ihren Platz.
MAX_ABGLEICH_MELDUNGEN_JE_RUNDE = 30

# T1-499 — Zustaende, die nichts Neues sagen, wenn die Plattform sie schon
# fuehrt. Nach jedem Start ist `_LAST_REPORTED` leer, und bis 0.38.1 meldete
# der erste Abgleich deshalb jeden offenen Auftrag als `working` zurueck, den
# die Plattform laengst als `working` kannte. Nur die nicht-endgueltigen
# Zustaende ohne Zahlen: ein Endzustand oder eine Teilausfuehrung traegt
# Angaben, die die Plattform vielleicht noch nicht hat.
_OHNE_NEUIGKEIT_WENN_BEKANNT = frozenset({"submitting", "working"})


# Was diese Bridge gegenüber IBKR kann. Die Feldnamen sind der Vertrag mit der
# Plattform (capabilitiesSchema) — v0.1.0 schickte hier vier andere Schlüssel,
# zwei davon existierten serverseitig überhaupt nicht.
#
# fractionalQtyPrecision=0: es werden ganze Stücke gehandelt. Steht die Zahl
# falsch, rundet die Plattform Ordermengen auf Bruchteile, die IBKR ablehnt.
_REPORTED_LOCK = threading.Lock()


def _dispatch_ist_abgelaufen(
    expires_at: Any, *, jetzt: datetime | None = None
) -> bool:
    """Ist die Frist dieser Freigabe verstrichen?

    Ohne Angabe wird NICHT abgelaufen: eine Plattform vor T1-103 sendet das
    Feld moeglicherweise nicht, und eine fehlende Angabe als „abgelaufen" zu
    lesen hiesse, jeden Auftrag zu verschlucken. Der Riegel auf der Plattform
    greift in dem Fall ohnehin.
    """
    if not expires_at:
        return False
    frist = _parse_iso(expires_at)
    if frist is None:
        return False
    return frist <= (jetzt or datetime.now(timezone.utc))


def _mehrkonten(ibkr: Any) -> tuple[str, ...] | None:
    """ADV-12 — die freigegebenen Konten eines Bridge-Logins, sonst `None`."""
    lesen = getattr(ibkr, "mehrkonten", None)
    return lesen() if callable(lesen) else None


def _handle_pending(
    api: OrdertuneApiClient,
    ibkr: IbkrClient,
    dispatch_id_map: dict[int, str],
    submitted: SubmittedStore,
    limits: LocalLimits | None = None,
    zwischendurch: Callable[[], None] | None = None,
) -> None:
    """Poll pending dispatches und submit die konformen an IBKR.

    ADV-12: bei einem Bridge-Login mit mehreren Konten liest und handelt jeder
    Auftrag im Fokus seines Zielkontos; danach ist der Fokus immer geloest.
    """
    try:
        _handle_pending_orders(
            api, ibkr, dispatch_id_map, submitted, limits, zwischendurch
        )
    finally:
        if _mehrkonten(ibkr) is not None:
            ibkr.fokus_setzen(None)


def _handle_pending_orders(
    api: OrdertuneApiClient,
    ibkr: IbkrClient,
    dispatch_id_map: dict[int, str],
    submitted: SubmittedStore,
    limits: LocalLimits | None = None,
    zwischendurch: Callable[[], None] | None = None,
) -> None:
    limits = limits or STANDARD_GRENZEN
    try:
        resp = api.get_pending()
    except Exception as exc:
        log.warning("get_pending failed: %s", exc)
        return

    if not resp.pending and not resp.cancelling:
        return

    konten = _mehrkonten(ibkr)
    # ADV-12: bei mehreren Konten je Auftrag, im Fokus seines Zielkontos.
    live_equity = ibkr.get_live_equity() if konten is None else 0.0

    for nummer, order in enumerate(resp.pending):
        if konten is not None:
            ibkr.fokus_setzen(None)
        # T1-525 — zwischen zwei Orders, nie mitten in einer, und erst nach
        # dem Fokus-Reset: der Herzschlag liest das ganze Login.
        if zwischendurch is not None and nummer > 0:
            try:
                zwischendurch()
            except Exception as exc:  # noqa: BLE001 - Stapel darf weiterlaufen
                log.warning("Heartbeat during batch failed: %s", exc)
        # T1-88b F7 — der zweite von zwei Riegeln.
        #
        # Der erste sitzt serverseitig in der WHERE-Klausel des Abholpfads.
        # Dieser hier greift, falls die Plattform einmal doch eine Zeile mit
        # Storno-Wunsch ausliefert: dann wird sie NICHT abgeschickt. Ohne ihn
        # ginge der Auftrag raus und die Bridge protokollierte im selben
        # Durchlauf, dass er storniert werden solle.
        if getattr(order, "cancel_requested", False):
            log.info(
                "Dispatch %s carries a cancel request — not submitting it.",
                order.dispatch_id,
            )
            continue

        # T1-103 H — der Riegel gegen den zweiten Echtauftrag.
        #
        # Die Plattform liefert einen Dispatch so lange aus, bis sie eine
        # Bestaetigung hat. Kam die Bestaetigung nicht durch — Zeitueberschrei-
        # tung, 502, Neustart —, steht dieselbe Zeile beim naechsten Abruf
        # wieder da, obwohl der Auftrag bei IBKR laengst liegt. Ohne diese
        # Abfrage ginge er ein zweites Mal hinaus.
        #
        # Statt abzusenden wird die Bestaetigung nachgeholt. Das ist der
        # Schritt, der wirklich fehlt.
        # T1-103 I — der zweite Riegel gegen den Auftrag von vorgestern.
        #
        # Der erste sitzt seit T1-103 in der WHERE-Klausel des Abholpfads. Wie
        # beim Storno-Riegel steht hier ein zweiter, und aus demselben Grund:
        # ein Versehen an dieser Stelle bewegt echtes Geld. Uhrenunterschiede
        # spielen keine Rolle — die Frist ist auf Sitzungsschluss plus halbe
        # Stunde gelegt, und so genau geht keine Rechneruhr daneben.
        if _dispatch_ist_abgelaufen(order.expires_at):
            log.warning(
                "Dispatch %s expired at %s and is not being submitted. A "
                "release is only good for its own trading session.",
                order.dispatch_id,
                order.expires_at,
            )
            continue

        if submitted.bereits_abgeschickt(order.dispatch_id):
            log.warning(
                "Dispatch %s was already sent to IBKR in this or an earlier "
                "session — not sending it again. Retrying the acknowledgement "
                "to Ordertune instead.",
                order.dispatch_id,
            )
            _retry_acknowledge(api, order.dispatch_id, dispatch_id_map)
            continue

        intent = order.order_intent
        # ── T1-414: Zielkonto ─────────────────────────────────────────
        #
        # Vor dem Sizing-Abgleich: wurde die Menge fuer ein anderes Konto
        # gerechnet, ist das der Grund, nicht eine Mengenabweichung.
        if konten is None:
            handelskonto = ibkr.trading_account()
            urteil, text = pruefe_zielkonto(intent.get("targetAccountId"), handelskonto)
        else:
            # ADV-12: Zielkonto muss freigegeben sein und in TWS stehen.
            ziel = intent.get("targetAccountId")
            urteil, text = pruefe_zielkonto_mehrere(ziel, konten, ibkr.managed_accounts())
        if urteil == ZIEL_WARTEN:
            log.warning("Dispatch %s: %s", order.dispatch_id, text)
            continue
        if urteil == ZIEL_ABWEISEN:
            log.warning("Dispatch %s: %s", order.dispatch_id, text)
            # Die angehaengten Beine gingen nie hinaus; ohne eigene Meldung
            # blieben sie auf `submitting` und ihr Lot ohne Ausstieg (T1-136).
            for dispatch_id in [order.dispatch_id, *(k["dispatchId"] for k in _attached_exits(intent))]:
                _report_rejected(api, dispatch_id, f"{ACCOUNT_MISMATCH}: {text}")
            continue
        if konten is not None:
            # Ab hier lesen Kapital, Bestand, Kurs und `order.account` nur
            # dieses Konto. Ist es doch nicht handelbar, faellt alles auf None.
            ibkr.fokus_setzen(ziel)
            handelskonto = ibkr.trading_account()
            if handelskonto != ziel:
                log.warning(
                    "Dispatch %s: account %s is not tradable right now. Holding it.",
                    order.dispatch_id,
                    mask_account(ziel),
                )
                continue
            live_equity = ibkr.get_live_equity()

        # ── Sizing-Recompute-Check ────────────────────────────────────
        #
        # T1-481: Regel und Text stehen in position_sizing.sizing_drift_message.
        # Geht die Pruefung durch, bleibt die Menge die des Servers.
        sizing_conf = intent.get("bridgeSizingConfig")
        if sizing_conf and live_equity > 0:
            server_qty = int(intent.get("qty", 0))
            drift_text = sizing_drift_message(server_qty, sizing_conf, live_equity)
            if drift_text is not None:
                log.warning(
                    "Sizing drift for dispatch %s: %s Rejecting.",
                    order.dispatch_id,
                    drift_text,
                )
                try:
                    api.result_order(
                        order.dispatch_id,
                        status="rejected",
                        reason_code="sizing_drift",
                        error_message=drift_text,
                    )
                except Exception as exc:
                    log.error("result_order failed for %s: %s", order.dispatch_id, exc)
                continue

        # ── T1-471: Notbremse mit Grenzen nur dieser Maschine ─────────
        #
        # Nach allen fachlichen Riegeln und unmittelbar vor dem Absenden. Die
        # Werte kommen nur aus bridge.env; siehe local_limits.py.
        notbremse = _pruefe_notbremse(ibkr, submitted, limits, intent, live_equity)
        if not notbremse.erlaubt:
            log.error("Dispatch %s stopped by the emergency brake: %s", order.dispatch_id, notbremse.grund)
            for dispatch_id in [order.dispatch_id, *(k["dispatchId"] for k in _attached_exits(intent))]:
                _report_rejected(api, dispatch_id, notbremse.grund or LOCAL_LIMIT_PRAEFIX)
            continue

        # ── Submit via IBKR ───────────────────────────────────────────
        #
        # T1-103 H — zwei Schritte, zwei Fehlerbehandlungen.
        #
        # Bis hierher lagen `place_order` und `ack_order` in EINEM try-Block mit
        # EINEM except, und dieses except meldete `rejected`. Damit hatte ein
        # Netzfehler beim Bestaetigen zwei Wirkungen, beide falsch:
        #
        #   - Die Plattform trug einen lebenden Auftrag als abgelehnt ein. Der
        #     Nutzer las „Rejected", haelt aber eine echte Position.
        #   - `rejected` ist ein Endzustand und gibt die Wiederfreigabe frei.
        #     Ein zweiter Klick — und zwei Auftraege auf dieselbe Position.
        #
        # Getrennt behandelt bedeutet jeder Fehler das, was er ist: Scheitert
        # das Absenden, liegt nichts beim Broker und `rejected` ist richtig.
        # Scheitert nur die Bestaetigung, liegt der Auftrag da und die Bridge
        # sagt darueber gar nichts — der naechste Abruf holt die Bestaetigung
        # nach, und der Vermerk oben verhindert das zweite Absenden.
        # T1-136 / T1-233 — die angehaengten Ausstiegsbeine, sofern die
        # Plattform welche mitgibt. Eine leere Liste heisst: gewoehnlicher
        # Einzelauftrag wie bisher.
        kinder = _attached_exits(intent)

        try:
            contract = make_contract(intent["symbol"])
            ib_order = translate_intent(intent)
            # T1-414: bei mehreren Konten verlangt IBKR das Konto; ohne Angabe
            # ging die Order ins TWS-Standardkonto. Gesetzt nur, wenn ein
            # Handelskonto feststeht — sonst wie bisher (T1-306).
            if handelskonto:
                ib_order.account = handelskonto
            # T1-109 — mit sprechendem Etikett, wenn die Plattform eines mitgibt.
            # Ohne Etikett entsteht exakt das Format von vorher.
            ib_order.orderRef = build_order_ref(
                order.dispatch_id, intent.get("orderRefLabel")
            )
            # T1-416: Strategiename und Zweck fuer die Auftragsliste im Cockpit.
            order_details.remember(order.dispatch_id, intent)

            kind_orders: list[Order] = []
            for kind in kinder:
                # Das Symbol steht nur am Elternteil — alle Beine handeln
                # denselben Wert, und es mehrfach ueber die Leitung zu schicken
                # hiesse, zwei Quellen fuer dieselbe Aussage zu haben.
                ko = translate_intent({**kind, "symbol": intent["symbol"]})
                ko.orderRef = build_order_ref(
                    kind["dispatchId"], kind.get("orderRefLabel")
                )
                if handelskonto:
                    ko.account = handelskonto
                order_details.remember(
                    kind["dispatchId"],
                    {"intent": "exit", "strategyName": intent.get("strategyName")},
                )
                kind_orders.append(ko)
            if kind_orders:
                # IBKRs Bracket-Muster: der Parent geht ungesendet hinaus, das
                # Kind zuletzt und mit `transmit=True`. Erst dann uebertraegt
                # TWS beide zusammen.
                #
                # Die Reihenfolge ist kein Stilfrage. Ginge der Parent sofort
                # scharf hinaus und fuellte, bevor das Kind bei IBKR ist, lehnte
                # IBKR das Kind ab — der Auftrag, an den es sich haengen soll,
                # ist dann schon abgeschlossen. Bei einem Limit, das im Geld
                # liegt, sind das Millisekunden.
                # T1-233: die Liste traegt jetzt beide Kinder. Nur das LETZTE
                # bekommt `transmit=True` — erst dann uebertraegt TWS die ganze
                # Gruppe. Die Funktion nahm von jeher eine Liste entgegen; sie
                # brauchte fuer diesen Vorgang keine Zeile Aenderung.
                apply_bracket_transmit_flags([ib_order, *kind_orders])

            # Der Vermerk steht VOR dem Absenden. Ein Vermerk ohne Auftrag
            # kostet eine ausgelassene Order — die der Nutzer erneut freigeben
            # kann. Ein Auftrag ohne Vermerk kostet einen zweiten Echtauftrag.
            submitted.vermerken(order.dispatch_id, zaehlt=notbremse.zaehlt)
            for kind in kinder:
                submitted.vermerken(kind["dispatchId"])
            trade = ibkr.place_order(contract, ib_order)

            # T1-233 — beide Kinder, und sie haengen am selben Elternteil.
            #
            # `parentId` kommt erst jetzt: die Auftragsnummer des Elternteils
            # steht erst fest, wenn TWS ihn angenommen hat.
            gesetzte_kinder: list[Any] = []
            for kind, kind_order in zip(kinder, kind_orders):
                kind_order.parentId = int(getattr(trade.order, "orderId", 0))
                try:
                    kind_trade = ibkr.place_order(contract, kind_order)
                except Exception as kind_exc:
                    # Der Parent liegt bei TWS und ist NICHT uebertragen — ohne
                    # das letzte Kind wird er es auch nie. Ein Auftrag, den die
                    # Plattform fuer lebend haelt und der nie an den Markt geht,
                    # ist der schlimmste der moeglichen Ausgaenge: er ist
                    # unsichtbar.
                    #
                    # T1-233: dasselbe gilt fuer ein halbes Paar. Ein Stop ohne
                    # seinen Schlussauktions-Partner ist kein Schutz, sondern
                    # ein einzelner Verkaufsauftrag. Also faellt ALLES —
                    # Elternteil und jedes schon gesetzte Geschwister.
                    log.error(
                        "attached exit failed for dispatch %s (parent %s): %s — "
                        "cancelling the staged parent and %d sibling(s)",
                        kind["dispatchId"],
                        order.dispatch_id,
                        kind_exc,
                        len(gesetzte_kinder),
                    )
                    for schon in [trade, *gesetzte_kinder]:
                        try:
                            ibkr.cancel_order(schon.order)
                        except Exception as storno_exc:
                            log.error(
                                "could not cancel staged order of dispatch %s: %s",
                                order.dispatch_id,
                                storno_exc,
                            )
                    submitted.vergessen(order.dispatch_id)
                    for k in kinder:
                        submitted.vergessen(k["dispatchId"])
                    _report_rejected(
                        api,
                        order.dispatch_id,
                        f"attached_exit_failed: {kind_exc}",
                    )
                    # Jedes Kind MUSS als abgeschlossen gemeldet werden. Bleibt
                    # eine Zeile auf `submitting`, liest `describeLotExit` sie
                    # als `in_flight` und der Roundtrip fasst das Lot nie wieder
                    # an — die Position haette dauerhaft keinen Ausstieg. Genau
                    # der Schaden, gegen den dieses Spec gebaut ist.
                    for k in kinder:
                        _report_rejected(
                            api,
                            k["dispatchId"],
                            f"attached_exit_failed: {kind_exc}",
                        )
                    break

                gesetzte_kinder.append(kind_trade)
                kind_ib_order_id = int(getattr(kind_trade.order, "orderId", 0))
                register_trade(dispatch_id_map, kind["dispatchId"], kind_trade)
                _acknowledge(api, kind["dispatchId"], kind_ib_order_id)
                log.info(
                    "Attached exit for dispatch %s: %s %s %s x%s — "
                    "ib_order_id=%s, parentId=%s, oca=%s",
                    kind["dispatchId"],
                    intent["symbol"],
                    kind["side"],
                    kind.get("orderType"),
                    kind["qty"],
                    kind_ib_order_id,
                    kind_order.parentId,
                    kind.get("ocaGroup") or "-",
                )
            # Liegt nicht jedes Kind, ist oben schon alles zurueckgenommen und
            # gemeldet worden — dann darf der Elternteil nicht als abgesetzt
            # verbucht werden.
            if len(gesetzte_kinder) != len(kinder):
                continue

        except Exception as exc:
            # Nichts ist hinausgegangen: der Vermerk faellt wieder weg, damit
            # ein spaeterer Versuch moeglich bleibt.
            submitted.vergessen(order.dispatch_id)
            log.error("submit failed for dispatch %s: %s", order.dispatch_id, exc)
            _report_rejected(api, order.dispatch_id, f"submit_error: {exc}")
            # T1-136: das Kind faellt mit. Es ist nie hinausgegangen, und seine
            # Zeile darf nicht auf `submitting` stehen bleiben — sonst haelt sie
            # den Roundtrip fuer dieses Lot dauerhaft zurueck.
            for kind in kinder:
                submitted.vergessen(kind["dispatchId"])
                _report_rejected(
                    api, kind["dispatchId"], f"parent_submit_error: {exc}"
                )
            continue

        ib_order_id = int(getattr(trade.order, "orderId", 0))
        # HB-1: Register mapping BEFORE ack so the status-callback can
        # find the dispatch_id if IBKR fires a fill-event faster than
        # our ack-round-trip.
        #
        # T1-88c: haelt jetzt beide Richtungen fest — die Rueckrichtung
        # braucht der Storno, um den Auftrag ueberhaupt zu finden.
        register_trade(dispatch_id_map, order.dispatch_id, trade)
        _acknowledge(api, order.dispatch_id, ib_order_id)
        log.info(
            "Submitted dispatch %s (%s %s x%s) — ib_order_id=%s",
            order.dispatch_id,
            intent["symbol"],
            intent["side"],
            intent["qty"],
            ib_order_id,
        )

    if konten is not None:
        ibkr.fokus_setzen(None)
    for dispatch_id in resp.cancelling:
        _handle_cancel(ibkr, dispatch_id)


# Dispatches, fuer die schon ein Storno an IBKR ging. Die Plattform liefert
# sie bei jedem Abruf erneut aus, bis der Broker bestaetigt hat — ohne diese
# Merkung ginge alle fuenf Sekunden ein weiterer Storno raus.
_CANCEL_SENT: set[str] = set()
# Dispatches, zu denen kein Auftrag auffindbar war. Nur damit die Warnung
# einmal erscheint statt im Fuenf-Sekunden-Takt.
_CANCEL_UNRESOLVED: set[str] = set()


# T1-471 — ohne Angabe aus bridge.env gelten die Vorgaben aus BridgeConfig.
STANDARD_GRENZEN = LocalLimits(
    max_order_value_pct=30.0,
    max_order_value_usd=None,
    max_orders_per_day=200,
)


def limits_aus_config(config: Any) -> LocalLimits:
    return LocalLimits(
        max_order_value_pct=float(config.max_order_value_pct),
        max_order_value_usd=(
            float(config.max_order_value_usd)
            if config.max_order_value_usd is not None
            else None
        ),
        max_orders_per_day=int(config.max_orders_per_day),
    )


def _pruefe_notbremse(
    ibkr: Any,
    submitted: SubmittedStore,
    limits: LocalLimits,
    intent: dict[str, Any],
    live_equity: float,
) -> Urteil:
    """T1-471 — Tagesgrenze, dann Wert je Bein (Elternteil und Kinder).

    T1-495: Die Klammer zaehlt einmal, ein Ausstieg aus gehaltener Position
    gar nicht. Das Urteil sagt in `zaehlt`, ob der Vermerk mitzaehlt.
    """
    kinder = _attached_exits(intent)
    symbol = str(intent.get("symbol") or "")
    menge_von = getattr(ibkr, "held_quantity", None)
    gehalten = menge_von(symbol) if callable(menge_von) else None

    # Die Tagesgrenze vor der Kursabfrage: die kann bei TWS warten, und eine
    # volle Grenze braucht keinen Kurs.
    zaehlt = zaehlt_zur_tagesgrenze(intent, kinder, gehalten)
    if zaehlt:
        heute = submitted.gezaehlt_seit(tagesbeginn_utc())
        urteil = pruefe_tagesgrenze(limits, heute, 1)
        if not urteil.erlaubt:
            return urteil

    preis_von = getattr(ibkr, "reference_price", None)
    tws_preis = preis_von(symbol) if callable(preis_von) else None

    if live_equity <= 0:
        log.warning(
            "Emergency brake: no account value from TWS, so the percentage "
            "limit cannot be checked for %s. The daily limit and "
            "MAX_ORDER_VALUE_USD still apply.",
            symbol or "?",
        )

    # T1-479: ein Kind ohne eigenen Preis (MOC, Market) erbt den hoechsten
    # Preis seines Einstiegs. Am 2026-12-03 lieferte TWS vor Handelsbeginn
    # keinen Kurs; der Einstieg trug Limit und Referenz, das MOC-Kind nichts,
    # und die ganze Klammer scheiterte an „no price". Sicher bleibt es, weil
    # `hoechster_preis` nur das Maximum nimmt: der geerbte Preis kann ein Bein
    # nie billiger machen, als TWS oder sein eigenes Limit es zeigt.
    eltern_preis = hoechster_preis(intent, tws_preis)
    for bein in [intent, *({**k, "symbol": symbol} for k in kinder)]:
        urteil = pruefe_orderwert(
            limits,
            intent=bein,
            kontowert_usd=live_equity,
            tws_preis=tws_preis if bein is intent else eltern_preis,
            # Ein angehaengtes Kind schliesst den neuen Elternteil, nicht den
            # Bestand. Es wird deshalb voll geprueft; sein Wert entspricht dem
            # des Elternteils, der eben durchging.
            gehalten=gehalten if bein is intent else None,
        )
        if not urteil.erlaubt:
            return urteil
    return Urteil(True, zaehlt=zaehlt)


def _attached_exits(intent: dict[str, Any]) -> list[dict[str, Any]]:
    """T1-233 — die Kinder der Klammer, ein oder zwei, in Absende-Reihenfolge.

    Loest `_attached_exit` (Einzelwert) ab. Der Grund liegt auf der
    Plattformseite: die Signalquelle liefert je Intraday-Einstieg einen Stop
    UND einen Schlussauktions-Auftrag, und die alte Auswahlregel wies zwei
    Beine ab — seit dem 8. September ging keine Klammer mehr hinaus.

    Der alte Schluessel `attachedExit` wird ausdruecklich NICHT mehr gelesen.
    Eine Plattform, die ihn noch schickt, ist aelter als diese Bridge; sie
    bekaeme sonst eine halbe Klammer, und das ist der eine Ausgang, den es
    nicht geben darf.

    Eng geprueft, Bein fuer Bein: `order_intent` ist ungetyptes JSON, und ein
    halb gefuelltes Feld waere hier schlimmer als ein fehlendes. Faellt EINES
    durch, faellt die ganze Klammer — ein Stop ohne seinen Partner am Markt ist
    schlimmer als kein Stop.
    """
    roh = intent.get("attachedExits")
    if not isinstance(roh, list) or not roh:
        return []
    geprueft: list[dict[str, Any]] = []
    for kind in roh:
        if not isinstance(kind, dict):
            return []
        if not isinstance(kind.get("dispatchId"), str) or not kind["dispatchId"]:
            return []
        if not isinstance(kind.get("orderType"), str) or not kind.get("side"):
            return []
        geprueft.append(kind)
    return geprueft


def _report_rejected(
    api: OrdertuneApiClient, dispatch_id: str, error_message: str
) -> None:
    """Meldet einen Auftrag als abgelehnt und ueberlebt das Scheitern dabei.

    Herausgezogen fuer T1-136: der Fall gibt es jetzt an drei Stellen (Parent
    gescheitert, Kind gescheitert, Kind mit dem Parent gefallen), und drei
    Abschriften desselben try/except waeren die Stelle, an der sie
    auseinanderlaufen.
    """
    try:
        api.result_order(
            dispatch_id,
            status="rejected",
            reason_code="rejected_by_broker",
            error_message=error_message,
        )
    except Exception as melde_fehler:
        log.error(
            "Could not report the failed submit for dispatch %s: %s. "
            "Ordertune will keep this row open until the reconcile "
            "round resolves it.",
            dispatch_id,
            melde_fehler,
        )


def _acknowledge(
    api: OrdertuneApiClient, dispatch_id: str, ib_order_id: int
) -> None:
    """T1-103 H — die Bestaetigung. Ihr Scheitern sagt nichts ueber den Auftrag.

    Der Auftrag liegt an dieser Stelle bereits bei IBKR. Geht die Bestaetigung
    nicht durch, ist das ein Problem der Leitung und keines des Handels — und
    die einzig richtige Antwort ist, es spaeter erneut zu versuchen. Was hier
    NICHT passieren darf, ist eine Aussage ueber den Auftrag: `rejected` waere
    gelogen, und die Luege gaebe die Wiederfreigabe frei.
    """
    try:
        api.ack_order(
            dispatch_id,
            broker_order_id=ib_order_id,
            submitted_at=datetime.now(timezone.utc).isoformat(),
        )
        with _ACK_LOCK:
            _ACK_PENDING.pop(dispatch_id, None)
    except Exception as exc:
        with _ACK_LOCK:
            _ACK_PENDING[dispatch_id] = ib_order_id
        log.error(
            "The order for dispatch %s IS at your broker (IBKR order %s), but "
            "Ordertune could not be told: %s. The order is untouched. The next "
            "poll retries the acknowledgement — no second order will be sent.",
            dispatch_id,
            ib_order_id,
            exc,
        )


def _retry_acknowledge(
    api: OrdertuneApiClient,
    dispatch_id: str,
    dispatch_id_map: dict[int, str],
) -> None:
    """Holt eine ausgebliebene Bestaetigung nach.

    Die Broker-Auftragsnummer kommt aus zwei Quellen, in dieser Reihenfolge:
    der gemerkten Fehlschlagliste dieser Sitzung, sonst der nach einem Neustart
    wiederhergestellten Zuordnung. Findet sich keine, bleibt es beim Vermerk —
    dann klaert der Abgleich (`/orders/unresolved`) den Fall, und ein zweites
    Absenden bleibt in jedem Fall aus.
    """
    with _ACK_LOCK:
        ib_order_id = _ACK_PENDING.get(dispatch_id)

    if ib_order_id is None:
        trade = trade_for_dispatch(dispatch_id)
        if trade is not None:
            ib_order_id = int(getattr(getattr(trade, "order", None), "orderId", 0)) or None
    if ib_order_id is None:
        with _DISPATCH_MAP_LOCK:
            for order_id, kennung in dispatch_id_map.items():
                if kennung == dispatch_id:
                    ib_order_id = order_id
                    break

    if ib_order_id is None:
        log.warning(
            "No IBKR order number known for dispatch %s — the reconcile round "
            "will resolve it. Not sending a second order.",
            dispatch_id,
        )
        return

    _acknowledge(api, dispatch_id, ib_order_id)


def _handle_cancel(ibkr: Any, dispatch_id: str) -> None:
    """T1-88c — einen Storno an IBKR schicken. Und sonst nichts.

    Es wird bewusst NICHTS an die Plattform gemeldet. Ob aus der Anfrage eine
    Stornierung wird, entscheidet IBKR; die Antwort kommt als
    Zustandsereignis mit Fehlercode 202 und laeuft durch dieselbe Pruefung,
    die seit T1-88b den Phantom-Storno abfaengt. Hier einen Erfolg zu melden
    waere derselbe Fehler mit umgekehrtem Vorzeichen.
    """
    if dispatch_id in _CANCEL_SENT:
        return

    trade = trade_for_dispatch(dispatch_id)
    if trade is None:
        if dispatch_id not in _CANCEL_UNRESOLVED:
            _CANCEL_UNRESOLVED.add(dispatch_id)
            log.warning(
                "Cancel requested for dispatch %s, but no matching order was "
                "found. It is probably no longer open at IBKR. If it still is, "
                "please cancel it in TWS.",
                dispatch_id,
            )
        return

    try:
        ibkr.cancel_order(trade.order)
        _CANCEL_SENT.add(dispatch_id)
        log.info(
            "Cancel for dispatch %s sent to IBKR. It is reported only once the "
            "broker confirms it.",
            dispatch_id,
        )
    except Exception as exc:
        log.error(
            "Cancel for dispatch %s failed: %s. It will be retried on the next "
            "poll.",
            dispatch_id,
            exc,
        )


# T1-249: die letzte Messung ueber den TWS-Export.
#
# Sie reist mit dem naechsten Herzschlag zur Plattform. Absichtlich eine
# MESSUNG und kein Urteil: was gelesen wurde, wie viel davon uns gehoerte,
# und wann. Ob das gut ist, entscheidet die Plattform.
#
# `None` heisst „in dieser Sitzung wurde noch kein Archiv angefasst" und ist
# ausdruecklich etwas anderes als „nichts gefunden".
_letzte_export_messung: dict[str, Any] | None = None


def export_messung() -> dict[str, Any] | None:
    """Die letzte Messung ueber den TWS-Export, oder None."""
    return _letzte_export_messung


def _export_messung(
    *,
    verzeichnis: str | None,
    gelesen: int,
    eigene: int,
    fremde: int,
    fremdes_konto: int,
    quarantaene: int,
    neuester_dateitag: str | None,
    verzeichnis_gesetzt: bool,
    konto_bekannt: bool,
    lesefehler: str | None = None,
) -> dict[str, Any]:
    """Der Meldekoerper fuer `exportStatus`, an EINER Stelle gebaut.

    Zwei Bauorte fuer denselben Koerper waeren zwei Gelegenheiten, ein Feld zu
    vergessen — und ein vergessenes Feld heisst auf der Plattform „unbekannt".
    """
    koerper: dict[str, Any] = {
        # Die Z-Form, nicht `+00:00`: die Plattform weist den Offset mit 422
        # ab. Derselbe Fallstrick, den T1-78 an Ack und Ergebnis schon einmal
        # gefunden hat.
        "readAt": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "filesRead": gelesen,
        "ownFills": eigene,
        "foreignRows": fremde,
        "otherAccountRows": fremdes_konto,
        "quarantinedRows": quarantaene,
        "newestFileDay": neuester_dateitag,
        # T1-249 (Nachtrag): WARUM nichts gelesen wurde. Ohne diese beiden
        # Angaben ist „kein Verzeichnis eingerichtet" von „Verzeichnis da, aber
        # leer" nicht zu unterscheiden — und das erste ist der Fall, um den es
        # geht.
        "exportDirConfigured": verzeichnis_gesetzt,
        "accountKnown": konto_bekannt,
        # T1-249 (Nachtrag 2026-09-28) — WELCHER Pfad. Der Owner hat drei Tage
        # lang einen vollstaendigen Export auf der Platte gehabt und konnte
        # nirgends sehen, wo die Bridge ueberhaupt sucht. Ein Vorgabewert, den
        # niemand sieht, ist ein Vorgabewert, den niemand berichtigen kann.
        "exportDir": verzeichnis,
    }
    if lesefehler is not None:
        koerper["readError"] = lesefehler
    return koerper


# T1-94: welche fremden Ausfuehrungen diese Sitzung schon gemeldet hat.
#
# Reine Sparsamkeit, KEINE Sicherung: der Abruf laeuft im Minutentakt und
# lieferte sonst dieselbe Ausfuehrung sechzigmal pro Stunde. Nach einem Neustart
# ist die Menge leer und alles wird erneut gemeldet — die Entdopplung liegt
# deshalb auf dem Server, denn nur er ueberlebt den Neustart.
_REPORTED_EXTERNAL: set[str] = set()

# Wie lange nach dem Abruf auf die Gebuehrenabrechnung gewartet wird. Sie
# trifft als eigenes, spaeteres Ereignis ein und wird nachtraeglich in dasselbe
# Fill-Objekt geschrieben; gemessen am 2026-08-17 im selben Sekundenbruchteil.
EXTERNAL_COMMISSION_GRACE_S = 2.0


def _handle_external_executions(api: OrdertuneApiClient, ibkr: IbkrClient) -> None:
    """Fragt nach Ausfuehrungen, die nicht von uns sind, und meldet sie.

    Laeuft im Heartbeat-Takt. Der Takt existiert ohnehin, und ein Abruf pro
    Minute ist der billigste Ausloeser, den es gibt.

    Bewusst NICHT an eine Positionsaenderung gekoppelt: Kauf und Verkauf
    zwischen zwei Takten heben sich im Bestand auf, und beide Zeilen waeren
    verloren.

    Faengt alles ab. Der Heartbeat ist das Lebenszeichen der Bridge; ein
    Fehlschlag hier darf ihn unter keinen Umstaenden mitreissen.
    """
    try:
        ibkr.executions()
        ibkr.sleep(EXTERNAL_COMMISSION_GRACE_S)
        fills = ibkr.fills()
        if not fills:
            return

        # Der Ordertyp haengt am Auftrag, nicht an der Ausfuehrung. Ueber die
        # permId laesst er sich dazuholen — aus offenen wie abgeschlossenen.
        order_types = order_types_by_perm_id(
            ibkr.all_open_trades() + ibkr.completed_trades(api_only=False)
        )

        bodies = external_execution_bodies(
            fills, order_types, _REPORTED_EXTERNAL,
            nur_konto=ibkr.trading_account(),
        )
    except Exception as exc:
        log.warning("Could not collect external executions: %s", exc)
        return

    for body in bodies:
        try:
            stored = api.report_external_execution(body)
        except Exception as exc:
            # Nicht vermerken: beim naechsten Takt erneut versuchen.
            log.warning(
                "Could not report external execution %s: %s",
                body["brokerExecId"],
                exc,
            )
            continue

        _REPORTED_EXTERNAL.add(body["brokerExecId"])
        if stored:
            log.info(
                "External execution recorded: %s %s %s @ %s (execId %s)",
                body["symbol"],
                body["side"],
                body["qty"],
                body["price"],
                body["brokerExecId"],
            )


#: Wie weit Datei und Live-Bericht zur selben Ausfuehrung auseinanderliegen
#: duerfen. Die Datei traegt Sekunden, der Bericht auch — ein Unterschied von
#: mehr als einer Minute ist keine Rundung, sondern ein Versatz.
ZEITVERSATZ_GRENZE_S = 90.0


def _pruefe_zeitzone(live: list[Any], archiv: list[Any]) -> float | None:
    """T1-207 — schreibt die TWS wirklich Ortszeit?

    ## Warum das nicht zu pruefen teuer waere

    Im Export-Dialog steht „Fuer die Uhrzeiten der Trades die lokale Zeitzone
    verwenden". Ist der Haken nicht gesetzt, schreibt die TWS UTC. Auf einer
    Maschine, die selbst auf UTC laeuft, faellt das nie auf — auf einer mit
    deutscher Zeit liegt jede nachgetragene Fuellung zwei Stunden daneben, und
    an der Tagesgrenze wird daraus ein falscher Kalendertag.

    Von aussen ist das nicht zu sehen: eine Uhrzeit sieht nicht falsch aus.

    ## Wie es trotzdem messbar ist

    An jedem Tag, an dem die Bridge lief, liegt dieselbe Ausfuehrung in BEIDEN
    Quellen — im Live-Bericht von IBKR (mit Zeitzone, unstrittig) und in der
    Datei. Ueber die Ausfuehrungskennung sind sie vergleichbar. Stimmen die
    Zeitpunkte nicht ueberein, ist die Einstellung falsch, und zwar genau um
    den gemessenen Versatz.

    Gibt den groessten gemessenen Versatz in Sekunden zurueck, oder `None`,
    wenn es nichts zu vergleichen gab. Entscheidet nichts — eine Fuellung wird
    deswegen nicht verworfen. Ein Versatz macht die Zeit ungenau, nicht die
    Menge, und eine gebuchte Fuellung mit schiefer Uhrzeit ist immer noch
    besser als eine fehlende.
    """
    if not live or not archiv:
        return None

    live_zeiten: dict[str, Any] = {}
    for fill in live:
        ex = getattr(fill, "execution", None)
        kennung = str(getattr(ex, "execId", "") or "") if ex is not None else ""
        wann = als_utc(getattr(ex, "time", None)) if ex is not None else None
        if kennung and wann is not None:
            live_zeiten[kennung] = wann

    groesster = 0.0
    getroffen = 0
    for fill in archiv:
        ex = getattr(fill, "execution", None)
        kennung = str(getattr(ex, "execId", "") or "") if ex is not None else ""
        drueben = live_zeiten.get(kennung)
        hier = als_utc(getattr(ex, "time", None)) if ex is not None else None
        if drueben is None or hier is None:
            continue
        getroffen += 1
        versatz = abs((hier - drueben).total_seconds())
        groesster = max(groesster, versatz)

    if not getroffen:
        return None
    if groesster > ZEITVERSATZ_GRENZE_S:
        log.warning(
            "TWS trade reports: the timestamps in the export are off by up to "
            "%.0f minutes against what IBKR reported live. In TWS open Global "
            "Configuration - Export Reports and switch ON 'Use the local time "
            "zone for trade times'. Until then a recovered fill can land on "
            "the wrong calendar day.",
            groesster / 60.0,
        )
    return groesster


#: T1-416 — so lange darf die TWS nach einer Fuellung brauchen, bis sie im
#: Export steht. Eingestellt ist ein Intervall von einer Minute; die Reserve
#: verhindert, dass jede frische Fuellung kurz als „Export aus" erscheint.
EXPORT_NACHLAUF = timedelta(minutes=15)


def fuellungstage_aus(
    fills: Iterable[Any], *, jetzt: datetime | None = None
) -> list[str]:
    """T1-416 — die Ortstage (YYYYMMDD) der Ausfuehrungen, die TWS gerade kennt.

    Ortszeit wie bei `trade_reports._tag_der_datei`: der Tag einer Datei ist
    der Tag, an dem der Rechner sie geschrieben hat. Ausfuehrungen ohne Zeit
    zaehlen nicht, ebenso wenig solche, die juenger sind als `EXPORT_NACHLAUF`.
    """
    grenze = (jetzt or datetime.now(timezone.utc)) - EXPORT_NACHLAUF
    tage: set[str] = set()
    for fill in fills:
        zeit = getattr(fill, "time", None)
        if isinstance(zeit, datetime) and zeit.tzinfo is not None and zeit <= grenze:
            tage.add(zeit.astimezone().strftime("%Y%m%d"))
    return sorted(tage)


#: T1-416 — der zuletzt protokollierte Befund, damit die Pruefung im Herzschlag
#: laufen kann, ohne jede Minute dieselbe Zeile zu schreiben.
_LETZTER_EXPORT_BEFUND: str | None = None


def _pruefe_export(
    export_dir: str | None, cockpit: Any | None = None, ibkr: Any | None = None
) -> Any:
    """T1-207 — taugt das Archiv der TWS als Quelle, und sagt es laut.

    Laeuft beim Start, bei jedem Wiederverbinden und (T1-416) in jedem
    Herzschlag. Der Befund geht ins Protokoll UND in den Zustandsblock: ein
    Kunde, der die Bridge als Fenster offen hat, soll nicht erst im Protokoll
    suchen muessen. Protokolliert wird nur, wenn sich der Befund aendert.

    T1-416: mit `ibkr` zaehlt, ob seit der neuesten Datei etwas gefuellt hat.
    Ohne Handel schreibt die TWS keine Datei, und eine ruhige Woche ist kein
    abgeschalteter Export.
    """
    global _LETZTER_EXPORT_BEFUND
    fuellungstage: list[str] | None = None
    if ibkr is not None:
        try:
            fuellungstage = fuellungstage_aus(ibkr.fills())
        except Exception as exc:  # pragma: no cover - dann die Altersregel
            log.debug("Could not read fills for the export check: %s", exc)
    bereit = trade_reports.pruefe(export_dir or "", fuellungstage=fuellungstage)
    if bereit.text != _LETZTER_EXPORT_BEFUND:
        _LETZTER_EXPORT_BEFUND = bereit.text
        if bereit.ok:
            log.info("%s", bereit.text)
        else:
            log.warning("%s", bereit.text)
    if cockpit is not None:
        try:
            cockpit.store.update(
                trade_export=bereit.zustand, trade_export_detail=bereit.text
            )
        except Exception as exc:  # pragma: no cover - Beiwerk
            log.debug("Could not update the cockpit state: %s", exc)
    return bereit


def _archiv_fuellungen(
    export_dir: str | None,
    report_store: Any | None,
    konto: str | None,
    *,
    heute: datetime | None = None,
) -> list[Any]:
    """T1-207 — was das Archiv der TWS zu diesem Konto hergibt.

    Faengt alles ab und gibt im Zweifel eine leere Liste zurueck. Ein
    unlesbares Archiv ist ein Befund, kein Abbruch.

    ## `heute` — der Nachtrag zu T1-282 (2026-10-09)

    `TradeReportStore.seit_tag(*, heute=None)` kann einen Tag entgegennehmen,
    diese Funktion konnte es nicht und reichte keinen weiter. Damit war jede
    Zusicherung ueber den GUTEN Fall nur so lange gueltig wie das
    Erstlauf-Fenster von 14 Tagen — sie war am Schreibtag gruen und verfiel
    danach lautlos.

    Zwei Zusicherungen in `test_t1_207_trade_reports.py` sind genau so
    gestorben: sie legen `trades.20260918.csv` an, und ab dem 2026-10-02
    liefert `seit_tag()` einen spaeteren Tag als den der Datei. Gemessen am
    2026-10-09: `seit_tag()` sagt `20260925`, die Datei traegt `20260918`,
    also wird sie nicht gelesen und `_archiv_fuellungen` gibt `[]` zurueck.
    Die Bridge-CI war seit dem 28.09. rot.

    **Das ist wortgleich der Befund aus `2f47744`** („der Pruefblock haengt
    nicht mehr an der Wanduhr"), wo dasselbe fuer `check_bericht` behoben
    wurde — diese beiden Aufrufer wurden dabei uebersehen. Ohne Argument gilt
    unveraendert die Uhr; im Betrieb aendert sich nichts.

    ## Das Konto

    Ohne scharfes Konto wird nichts gelesen: auf einer Maschine koennen Papier-
    und Echtkonto denselben Ordner beschreiben, und eine Fuellung dem falschen
    Buch zuzuschlagen waere genau der Fehler, gegen den dieser Vorgang gebaut
    ist.
    """
    global _letzte_export_messung

    # T1-249 (Nachtrag 2026-09-28) — hier stand ein nacktes `return []`, und
    # damit war ausgerechnet der wichtigste Zustand unsichtbar.
    #
    # Ein Kunde OHNE eingerichteten Export erreichte diese Zeile bei jedem
    # Herzschlag, kehrte zurueck, bevor irgendetwas gemessen wurde, und die
    # Plattform bekam kein `exportStatus`. Dort heisst ein fehlendes Feld
    # „unbekannt" (alte Bridge) — der Zustand `nicht_eingerichtet` war also
    # gar nicht erreichbar.
    #
    # Gemessen am 2026-09-28 auf dem Windows-VPS des Owners: das Verzeichnis
    # existiert und traegt `trades.20260925`, und die Plattform meldete
    # trotzdem nichts.
    #
    # Ein Nichtwissen zu melden ist nicht dasselbe wie nichts zu melden.
    if not export_dir or report_store is None or not konto:
        _letzte_export_messung = _export_messung(
            verzeichnis=export_dir,
            gelesen=0,
            eigene=0,
            fremde=0,
            fremdes_konto=0,
            quarantaene=0,
            neuester_dateitag=None,
            verzeichnis_gesetzt=bool(export_dir),
            konto_bekannt=bool(konto),
        )
        return []
    # T1-282-Nachtrag: der Tag reist mit, sonst ist der Parameter oben
    # Zierde und die Zusicherungen verfallen weiter.
    seit = report_store.seit_tag(heute=heute)
    try:
        lesung = trade_reports.lies_archiv(export_dir, konto, seit_tag=seit)
    except Exception as exc:  # pragma: no cover - defensiv
        log.warning("Could not read the TWS trade reports: %s", exc)
        # Auch ein Lesefehler ist eine Aussage. Ohne sie saehe ein Archiv, das
        # sich nicht lesen laesst, aus wie eines, das nicht existiert.
        _letzte_export_messung = _export_messung(
            verzeichnis=export_dir,
            gelesen=0,
            eigene=0,
            fremde=0,
            fremdes_konto=0,
            quarantaene=0,
            neuester_dateitag=None,
            verzeichnis_gesetzt=True,
            konto_bekannt=True,
            lesefehler=str(exc)[:200],
        )
        return []

    for zeile in lesung.abgelehnt:
        log.warning("TWS trade report skipped - %s", zeile)
    for zeile in lesung.quarantaene[:MAX_QUARANTAENE_ZEILEN]:
        log.warning("TWS trade report line skipped - %s", zeile)
    uebrig = len(lesung.quarantaene) - MAX_QUARANTAENE_ZEILEN
    if uebrig > 0:
        log.warning("TWS trade reports: %s more unusable line(s).", uebrig)
    if lesung.fremde:
        # T1-208 bucht sie; bis dahin soll wenigstens sichtbar sein, dass hier
        # etwas liegt. Eine unerklaerte Bestandsaenderung ist der Anfang jeder
        # Fehlzuordnung.
        log.info(
            "TWS trade reports: %s execution(s) in this account were not "
            "placed through Ordertune. They are not booked.",
            lesung.fremde,
        )

    # Der stille Totalausfall: die Kennung, die IBKR am Draht meldet, passt
    # nicht zu der in der Datei. Dann liest die Bridge brav jeden Tag ein
    # Archiv, verwirft jede Zeile, und die Bereitschaftspruefung sagt trotzdem
    # „ok". Genau dieser Zustand muss laut sein.
    if lesung.fremdes_konto and not lesung.fuellungen and not lesung.fremde:
        log.warning(
            "TWS trade reports: %s execution(s) found, but none belong to "
            "account %s. Either this Bridge is connected to a different "
            "account than the one TWS exports, or two accounts share the "
            "folder. No fill can be recovered while this is the case.",
            lesung.fremdes_konto,
            mask_account(konto),
        )

    report_store.vermerken(lesung.neuester_dateitag)

    # Diese Zeile stand bis 0.25.1 auf DEBUG — und damit unsichtbar, weil das
    # Standard-Protokoll auf INFO laeuft. Am 23.09. hat genau das eine Stunde
    # gekostet: das Protokoll belegte, wie viele FREMDE Zeilen gefunden wurden,
    # und schwieg darueber, wie viele eigene. Ob der Leser nichts fand oder der
    # Abgleich nichts damit anfing, war von aussen nicht zu unterscheiden.
    #
    # Eine Null ist hier die wichtigere Zahl als jede andere: sie heisst, dass
    # in diesem Archiv nichts liegt, was der Bridge gehoert.
    log.info(
        "TWS trade reports: %s of our execution(s) in %s file(s), read from "
        "day %s onward.",
        len(lesung.fuellungen),
        lesung.gelesene_dateien,
        seit,
    )

    # T1-249 — dieselben Zahlen, die oben ins Protokoll gehen, gehen jetzt
    # auch zur Plattform. Sie standen immer schon in der Lesung; sie haben nur
    # nie den Rechner des Kunden verlassen.
    _letzte_export_messung = _export_messung(
        verzeichnis=export_dir,
        gelesen=lesung.gelesene_dateien,
        eigene=len(lesung.fuellungen),
        fremde=lesung.fremde,
        fremdes_konto=lesung.fremdes_konto,
        quarantaene=len(lesung.quarantaene),
        # Der juengste Tag, den eine angefasste DATEI trug. Daran erkennt die
        # Plattform einen Export, der seit Tagen nichts Neues liefert — auch
        # dann, wenn keine Zeile davon uns gehoerte.
        neuester_dateitag=lesung.neuester_dateitag,
        verzeichnis_gesetzt=True,
        konto_bekannt=True,
    )

    return list(lesung.fuellungen)


def miss_den_export(
    ibkr: IbkrClient,
    *,
    export_dir: str | None,
    report_store: Any | None,
) -> list[Any]:
    """T1-249 (Nachtrag 2026-09-28) — das Archiv wird JEDEN Takt gemessen.

    ## Der Fehler, aus dem das entstanden ist

    Der Aufruf von `_archiv_fuellungen` stand mitten in
    `_handle_order_reconcile` — hinter dessen erster Abbruchbedingung:

        rows = api.get_unresolved()
        if not rows:
            return          # <- hier war Schluss

    Damit hing die Export-MESSUNG an einer Frage, die mit ihr nichts zu tun
    hat: „gibt es gerade einen ungeklaerten Auftrag?". Auf einem ruhigen Konto
    lautet die Antwort immer nein. Dann wurde das Archiv nie gelesen,
    `_letzte_export_messung` blieb `None`, und der Herzschlag liess das Feld
    weg — was auf der Plattform „diese Bridge sagt nichts dazu" heisst.

    Gemessen am 2026-09-28 auf dem VPS des Owners: Bridge 0.29.2, Herzschlag im
    Minutentakt, Cockpit zeigte den Pfad und „reading it" — und in zwoelf
    aufeinanderfolgenden Herzschlaegen stand auf der Plattform `exportStatus:
    FEHLT`. Das Cockpit las `trade_reports.pruefe`, ein anderer Weg; es sah
    also richtig aus und belegte das Falsche.

    ## Warum vor dem Herzschlag

    Der Herzschlag traegt `export_messung()` mit. Liefe die Messung danach,
    ginge jeder Herzschlag mit dem Stand des VORIGEN Takts raus — und der
    allererste mit gar keinem. Ein Takt Verzug ist hier nicht schlimm, aber er
    ist auch nicht noetig.

    Der Rueckgabewert ist derselbe wie bisher: die Fuellungen aus dem Archiv,
    die der Abgleich danach braucht. Gelesen wird also weiterhin **einmal** je
    Takt, nur nicht mehr als Nebenwirkung von etwas anderem.
    """
    # T1-119 — mit welchem Depot diese Sitzung verbunden ist. `None` bei
    # mehreren verwalteten Konten; dann wird das Archiv bewusst nicht gelesen,
    # denn eine Fuellung dem falschen Buch zuzuschlagen ist teurer als sie
    # nicht zu lesen. `_archiv_fuellungen` meldet diesen Fall als Messung.
    try:
        konto = ibkr.trading_account()
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Could not resolve the connected account: %s", exc)
        konto = None

    return _archiv_fuellungen(export_dir, report_store, konto)


def mit_eigenem_protokoll(completed_by_ref: dict[str, Any]) -> dict[str, Any]:
    """T1-416 — ein abgeschlossener Auftrag mit dem Protokoll dieser Sitzung.

    `reqCompletedOrders` liefert Auftraege ohne Protokoll; eine Ablehnung (201)
    ist daran nicht zu erkennen, und der Abgleich meldete sie als Storno ohne
    Grund (Welzel, 2026-11-12, „Die Boerse ist geschlossen"). Hat diese Sitzung
    den Auftrag selbst gestellt, traegt ihr eigener Gegenstand das Protokoll —
    dann gilt er. Ersetzt wird nur, was IBKR bereits als abgeschlossen fuehrt,
    und nur, wenn das eigene Protokoll eine Ablehnung belegt. Sonst koennte ein
    veralteter eigener Zustand (etwa `Submitted`) eine Fuellung verdecken.
    """
    with _DISPATCH_MAP_LOCK:
        eigene = dict(_TRADES_BY_DISPATCH)
    ergebnis = dict(completed_by_ref)
    for dispatch_id in completed_by_ref:
        lebend = eigene.get(dispatch_id)
        if lebend is not None and rejection_reason(lebend) is not None:
            ergebnis[dispatch_id] = lebend
    return ergebnis


def _handle_order_reconcile(
    api: OrdertuneApiClient,
    ibkr: IbkrClient,
    session_connected_at: datetime,
    *,
    export_dir: str | None = None,
    report_store: Any | None = None,
    aus_archiv: list[Any] | None = None,
) -> None:
    """T1-98 — was die Plattform als offen fuehrt, gegen das, was IBKR kennt.

    Faengt alles ab. Der Abgleich ist eine Zusatzleistung; sein Fehlschlag darf
    weder den Heartbeat noch den Sendeweg beruehren.

    Die Zuordnung laeuft ueber den Auftragsvermerk `ot-<dispatchId>` und NICHT
    ueber die Auftragsnummer: die wechselt mit der Client-Kennung, der Vermerk
    nicht. Genau deshalb funktioniert der Wiederaufbau nach einem Neustart
    ueberhaupt.
    """
    try:
        rows = api.get_unresolved()
    except Exception as exc:
        # Auch ein 404 landet hier — eine Plattform vor T1-98 kennt den Weg
        # nicht. Ohne Sollmenge wird nichts entschieden, und das ist richtig.
        log.debug("Could not fetch unresolved dispatches: %s", exc)
        return

    if not rows:
        return

    unresolved = [
        UnresolvedDispatch(
            dispatch_id=row["dispatchId"],
            symbol=row.get("symbol", ""),
            submitted_at=_parse_iso(row.get("submittedAt")),
            # T1-119: wonach hier ueberhaupt gesucht wird. Eine Plattform vor
            # T1-119 liefert das Feld nicht — dann bleibt es None und der
            # Abgleich entscheidet wie bisher.
            account_id=row.get("accountId") or None,
        )
        for row in rows
        if row.get("dispatchId")
    ]

    open_query_failed = False
    try:
        open_by_ref = _by_dispatch_ref(ibkr.open_trades())
    except Exception as exc:
        # Eine leere Ablage aus einem Abfragefehler saehe aus wie ein leeres
        # Buch — und daraus wuerde die Aussage "IBKR kennt keinen deiner
        # Auftraege mehr". Dieselbe Unterscheidung wie bei den Positionen in
        # T1-99: kein Eintrag ist etwas anderes als keine Antwort.
        log.warning("Could not query open orders for reconcile: %s", exc)
        open_by_ref = {}
        open_query_failed = True

    completed_by_ref: dict[str, Any] = {}
    if not open_query_failed:
        try:
            completed_by_ref = _by_dispatch_ref(
                ibkr.completed_trades(api_only=False)
            )
        except Exception as exc:
            # Der Grund fehlt dann, der Abgleich laeuft trotzdem: ohne die
            # abgeschlossenen Auftraege wird ein verschollener Auftrag als
            # ungeklaert gemeldet statt als abgelehnt. Das ist die schwaechere,
            # aber nie die falsche Aussage.
            log.warning("Could not query completed orders: %s", exc)
    completed_by_ref = mit_eigenem_protokoll(completed_by_ref)

    # T1-105: die Ausfuehrungsberichte des Tages. Sie tragen die Zahlen, die
    # der abgeschlossene Auftrag nicht traegt — gemessen am 2026-08-19 an drei
    # echten Ausfuehrungen. Derselbe Abruf, den `external_executions` fuer die
    # FREMDEN Handel macht; hier wird die andere Haelfte gelesen.
    # T1-119 — mit welchem Depot diese Sitzung verbunden ist.
    #
    # `None` bei mehreren verwalteten Konten; dann wird nicht entschieden und
    # der Abgleich laeuft wie vor T1-119. Faengt alles ab: ein Fehlschlag hier
    # darf den Abgleich nicht mitreissen, und ohne Kennung ist er weiterhin
    # gueltig, nur weniger genau.
    #
    # T1-207 hat diesen Block nach VORNE gezogen: das Archiv der TWS wird ohne
    # scharfes Konto gar nicht erst gelesen.
    try:
        verbundenes_konto = ibkr.trading_account()
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Could not resolve the connected account: %s", exc)
        verbundenes_konto = None

    heutige: list[Any] = []
    try:
        heutige = list(ibkr.fills())
    except Exception as exc:
        # Ohne sie faellt der Abgleich auf das Verhalten von 0.9.1 zurueck:
        # ein Auftrag ohne Mengenangabe bleibt ungeklaert. Schwaecher, nie
        # falsch.
        log.warning("Could not read executions for reconcile: %s", exc)

    # ── T1-207: der vierte Zeuge ─────────────────────────────────────────────
    #
    # Hier stand der 7-Tage-Abruf aus T1-203. Er ist entfernt, und zwar nicht
    # aus Aufraeumlust: am 2026-09-22 mit einer eigenen Sonde gemessen, verlaesst
    # `reqExecutions` auch MIT Zeitfilter den laufenden Tag nicht. Fuenf
    # Fuellungen vom 18.09. lagen im Sieben-Tage-Fenster, die Sonde bekam null
    # zurueck. Der Abruf kostete eine Anfrage je Wiederverbinden und stand als
    # Beleg fuer eine Heilung im Code, die es nie gab — teurer als kein Code.
    #
    # Was es wirklich kann, schreibt die TWS selbst auf die Platte. Absichtlich
    # unabhaengig vom Abruf oben: ein Fehler beim Broker darf das Archiv nicht
    # mitreissen, und umgekehrt.
    # Gereicht statt selbst gelesen: `miss_den_export` hat den Takt schon
    # gemessen, bevor der Herzschlag rausging. Ein zweites Lesen hier waere
    # eine zweite Messung desselben Takts — und die zweite faende, dank der
    # fortgeschriebenen Marke, weniger Zeilen als die erste.
    #
    # `None` heisst „niemand hat gemessen"; dann liest dieser Weg wie frueher
    # selbst. Das haelt die Funktion fuer sich genommen gueltig, statt sie von
    # einer Reihenfolge abhaengig zu machen, die man beim Lesen nicht sieht.
    if aus_archiv is None:
        aus_archiv = _archiv_fuellungen(export_dir, report_store, verbundenes_konto)
    _pruefe_zeitzone(heutige, aus_archiv)

    fills_by_ref: dict[str, Any] = {}
    try:
        # Der laufende Tag ZUERST: `fills_by_dispatch` dedupt ueber `execId`,
        # und so gewinnt der Live-Bericht mit seiner Gebuehr gegen die Zeile
        # aus der Datei, falls beide dieselbe Ausfuehrung tragen.
        fills_by_ref = fills_by_dispatch(heutige + aus_archiv)
    except Exception as exc:  # pragma: no cover - defensiv
        log.warning("Could not group executions for reconcile: %s", exc)

    actions = reconcile_open_dispatches(
        unresolved=unresolved,
        open_by_ref=open_by_ref,
        completed_by_ref=completed_by_ref,
        session_connected_at=session_connected_at,
        open_query_failed=open_query_failed,
        fills_by_ref=fills_by_ref,
        connected_account=verbundenes_konto,
    )

    # T1-499: wie die Plattform jeden Auftrag gerade fuehrt. Eine Plattform
    # vor T1-499 liefert das Feld nicht; dann wird wie bisher gemeldet.
    plattform_zustand = {
        row["dispatchId"]: row.get("status")
        for row in rows
        if row.get("dispatchId")
    }

    gesendet = 0
    aufgeschoben = 0
    for action in actions:
        if (
            action.status in _OHNE_NEUIGKEIT_WENN_BEKANNT
            and not action.fill_qty
            and plattform_zustand.get(action.dispatch_id) == action.status
        ):
            # Die Plattform kennt diesen Zustand. Gemerkt wird er trotzdem,
            # damit ein spaeterer Wechsel als Neuigkeit erkannt wird.
            should_report(action.dispatch_id, action.status)
            continue
        if gesendet >= MAX_ABGLEICH_MELDUNGEN_JE_RUNDE:
            aufgeschoben += 1
            continue
        vorher = _vorher_gemeldet(action.dispatch_id)
        if not should_report(action.dispatch_id, action.status):
            continue
        gesendet += 1
        try:
            # T1-104: die Zahlen einer nachgeholten Ausfuehrung reisen mit.
            # Ohne sie war `filled` fuer die Plattform wertlos — der Bestand
            # entsteht aus der Menge, nicht aus dem Wort.
            api.result_order(
                action.dispatch_id,
                status=action.status,
                fill_qty=action.fill_qty,
                fill_price=action.fill_price,
                commission_usd=action.commission_usd,
                # T1-207: der gemessene Zeitpunkt, wenn es einen gibt.
                # `datetime.now()` war hier fuer eine Fuellung des laufenden
                # Tages ein paar Sekunden daneben — fuer eine aus dem Archiv
                # nachgetragene waeren es Tage, und der Kalendertag der
                # Buchung haengt daran.
                filled_at=(
                    action.filled_at.isoformat()
                    if action.filled_at is not None
                    else (
                        datetime.now(timezone.utc).isoformat()
                        if action.fill_qty
                        else None
                    )
                ),
                reason_code=action.reason_code,
                error_message=action.error_message,
                # T1-137: der Nachweis reist auch auf diesem Weg mit. Ohne ihn
                # belegten Ereignispfad und Abgleichslauf dasselbe Ende
                # verschieden.
                broker_confirmed_end=action.broker_confirmed_end,
            )
            if action.fill_qty:
                log.info(
                    "Reconciled dispatch %s -> %s, %s shares at %s. This "
                    "execution happened while the Bridge was not connected; "
                    "Ordertune has it now.",
                    action.dispatch_id,
                    action.status,
                    action.fill_qty,
                    action.fill_price,
                )
            else:
                # T1-137: „reconcile" benennt den Weg. Bei der Diagnose des
                # Befundes vom 2026-08-31 liess sich aus den Protokollen nicht
                # ablesen, WELCHER der beiden Wege gemeldet hatte — der Grund
                # war nur aus dem Abstand von 54 Sekunden zu erschliessen.
                log.info(
                    "Reconciled dispatch %s -> %s (%s) [path=reconcile]",
                    action.dispatch_id,
                    action.status,
                    action.reason_code,
                )
        except RateLimited as exc:
            _meldung_zuruecknehmen(action.dispatch_id, action.status, vorher)
            # Der Rest der Runde liefe in dieselbe Grenze. Er bleibt
            # ungemeldet und kommt im naechsten Takt dran.
            log.warning(
                "Ordertune asked the Bridge to slow down (retry after %.0fs). "
                "The remaining status reports follow in the next reconcile "
                "round.",
                exc.retry_after,
            )
            return
        except Exception as exc:
            _meldung_zuruecknehmen(action.dispatch_id, action.status, vorher)
            log.warning(
                "Could not report reconciled dispatch %s: %s. It will be "
                "reported again in the next reconcile round.",
                action.dispatch_id,
                exc,
            )

    if aufgeschoben:
        log.info(
            "Reconcile sent %d status report(s); %d more follow in the next "
            "round to stay within Ordertune's rate limit.",
            gesendet,
            aufgeschoben,
        )


def _by_dispatch_ref(trades: Iterable[Any]) -> dict[str, Any]:
    """Auftragsliste -> Ablage nach Dispatch-Kennung.

    Auftraege ohne unseren Vermerk fallen weg: was ohne `ot-`-Kennung im Buch
    liegt, hat der Nutzer selbst gestellt und geht uns nichts an. Dieselbe
    Grenze wie bei den fremden Positionen in T1-94.
    """
    out: dict[str, Any] = {}
    for trade in trades:
        dispatch_id = dispatch_id_from_order_ref(
            getattr(getattr(trade, "order", None), "orderRef", None)
        )
        if dispatch_id:
            out[dispatch_id] = trade
    return out


def _parse_iso(value: Any) -> datetime | None:
    """ISO-Zeitpunkt von der Leitung, oder nichts.

    `None` heisst hier "kein Absendezeitpunkt bekannt", und der Abgleich
    entscheidet daraufhin nichts — ohne ihn laesst sich der Riegel gegen das
    Phantom nicht stellen.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _open_orders_fuer_bericht(
    ibkr: IbkrClient,
) -> tuple[list[dict[str, Any]], bool] | None:
    """Die eigenen offenen Auftraege fuer den Rueckbericht, oder `None`.

    `None` heisst „nicht erhoben" und laesst das Feld auf der Leitung weg. Das
    ist wichtig: eine leere Liste ist die Aussage „nichts offen", und die
    Plattform darf daraus schliessen duerfen. Scheitert die Abfrage, sagen wir
    lieber nichts als etwas Falsches.

    T1-312 — gibt zusaetzlich zurueck, ob die Liste gekuerzt wurde. Ohne diese
    Angabe deutet die Plattform jede Luecke als „nicht mehr beim Broker".
    """
    try:
        auftraege, gekuerzt = wire_open_orders(ibkr.open_trades())
    except Exception as exc:  # pragma: no cover — Verbindungsfehler
        log.debug("open-order report skipped: %s", exc)
        return None
    if gekuerzt:
        # T1-312: sichtbar machen, dass der Deckel greift. Die Flaeche sagt
        # dazu bewusst nichts (Owner-Entscheid 2026-10-09) — die Trunkierung
        # ist ein Betriebsereignis und gehoert hierher.
        log.warning(
            "open-order report truncated: reporting %d of at least %d own "
            "orders (cap %d). Orders beyond the cap are not checked against "
            "the broker; the platform will stay silent on them.",
            len(auftraege),
            len(auftraege) + 1,
            MAX_OPEN_ORDERS_REPORTED,
        )
    return auftraege, gekuerzt


def _handle_heartbeat(
    api: OrdertuneApiClient, ibkr: IbkrClient
) -> tuple[Any | None, Exception | None]:
    """T1-101 B-1/B-4: die gesendete Momentaufnahme und, falls es schiefging, warum.

    Rein additiv — am Verhalten des Herzschlags aendert sich nichts. Der
    Rueckgabewert speist den Zustandsblock des Cockpits, ohne dass dafuer ein
    zweites Mal bei IBKR angefragt werden muesste.

    Die Ausnahme wird mitgegeben, weil „der Herzschlag kam nicht durch" auf der
    Flaeche zu wenig ist: ein widerrufener Token und ein ausgefallenes Netz
    sehen gleich aus und verlangen Verschiedenes. Zugeordnet wird sie in
    `failures.py`, wo auch die Startfehler zugeordnet werden (E-6).
    """
    if not ibkr.is_connected():
        log.warning("heartbeat: IBKR disconnected — skipping snapshot push")
        return None, None
    # T1-405: steht der Zugriff nicht auf `writable`, wird er in Abstaenden neu
    # gemessen. Bis 0.35.1 geschah das nur beim Verbinden; eine Vermutung aus
    # einem langsamen Start blieb dann bis zum naechsten Neustart stehen.
    try:
        ibkr.recheck_write_access_if_due()
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("write access recheck failed: %s", exc)
    try:
        snap = ibkr.account_snapshot()
        # T1-99: der Heartbeat geht auch ohne Depotauskunft raus — er ist
        # zuerst ein Lebenszeichen. Ohne ihn hielte der Offline-Erkenner die
        # Bridge fuer tot, und der Nutzer suchte den Fehler an der falschen
        # Stelle. Die fehlende Liste sagt der Plattform genau das, was der
        # Fall ist: Verbindung steht, Depot noch unbekannt.
        if snap.positions is None:
            log.warning(
                "heartbeat: portfolio still unknown — sending a plain "
                "liveness beat without positions. Ordertune will not book any "
                "position as sold while this lasts."
            )
        antwort = api.heartbeat(
            cash=snap.cash,
            equity=snap.equity,
            currency=snap.currency,
            positions=snap.positions,
            gateway_status=snap.gateway_status,
            capabilities=IBKR_CAPABILITIES,
            # T1-107: die Kennung wurde seit T1-103 O erhoben und nie
            # uebertragen. `None` bei mehreren verwalteten Konten — dann laesst
            # `heartbeat` das Feld weg, und die Plattform behandelt den
            # Snapshot als nicht identifiziert.
            account=snap.account,
            # T1-252: der gedrehte Kurs zur Plattformwaehrung. `None` heisst
            # „nicht zweifelsfrei bildbar" — dann laesst `heartbeat` das Feld
            # weg und die Plattform blockiert wie bisher.
            fx_rate_usd=snap.fx_rate_usd,
            # T1-335: Margin und Tagesergebnis. `None` laesst das Feld weg.
            account_metrics=snap.metrics,
            # T1-114: die Antwort auf `reqOpenOrders`, die bis hierher nur als
            # Ja/Nein fuer die Schreibrechte ausgewertet und dann verworfen
            # wurde. Sie beantwortet die Frage, die der Owner an drei Tagen in
            # drei Formen gestellt hat: liegt beim Broker wirklich das, was wir
            # gesendet haben?
            # T1-312: dazu die Angabe, ob die Liste gekuerzt wurde. Ohne sie
            # deutet die Plattform jede Luecke als „nicht mehr beim Broker" —
            # am 2026-10-09 sieben Mal, alle falsch.
            open_orders_report=_open_orders_fuer_bericht(ibkr),
            # T1-249: was der TWS-Export hergibt. `None`, solange in dieser
            # Sitzung kein Archiv angefasst wurde — das ist etwas anderes als
            # „nichts gefunden", und die Plattform unterscheidet es.
            export_status=export_messung(),
            # T1-276: ALLE Konten unter diesem Login, nicht nur das Handelskonto
            # in `account` oben. Die Liste wurde bis hierher geholt, auf ein
            # Ja/Nein reduziert und verworfen — genau die Fehlerklasse dieser
            # Reihe: wir haben die Messung und benutzen sie nicht.
            #
            # `None` heisst „nicht erhoben"; dann laesst `heartbeat` das Feld weg
            # und die Plattform liest „diese Fassung sagt es nicht". Eine leere
            # Liste ist eine Aussage und geht raus.
            managed_accounts=ibkr.managed_accounts(),
            # T1-405: der gemessene Auftragszugriff. Bis 0.35.1 nur lokal.
            write_access=ibkr.write_access().state,
            # ADV-12: je freigegebenem Konto eines Bridge-Logins. `None` laesst
            # das Feld weg (interactive.ordertune.com, oder noch keine Antwort).
            account_snapshots=_schnappschuesse_je_konto(ibkr),
        )
        # T1-414: das Handelskonto gilt ab dem naechsten Lesen und fuer jeden
        # folgenden Auftrag. Sagt die Plattform nichts (aeltere Fassung),
        # bleibt alles, wie es war.
        if antwort.konto_gemeldet:
            ibkr.set_trading_account(antwort.konto)
            # ADV-12: nur eine lesbare Antwort aendert die Kontenliste; ohne
            # `tradingAccountIds` faellt die Bridge in den Betrieb mit einem Konto.
            ibkr.set_trading_accounts(antwort.konten)
        return snap, None
    except Exception as exc:
        log.warning("heartbeat push failed: %s", exc)
        return None, exc


def _schnappschuesse_je_konto(ibkr: IbkrClient) -> list[dict[str, Any]] | None:
    """ADV-12 — je freigegebenem Konto, das TWS nennt, ein Schnappschuss.

    Ein Konto, das TWS nicht nennt oder dessen Lesen scheitert, fehlt in der
    Liste: fehlend heisst „unbekannt", nicht „leer" (T1-99).
    """
    konten = _mehrkonten(ibkr)
    if konten is None:
        return None
    verwaltet = ibkr.managed_accounts() or []
    out: list[dict[str, Any]] = []
    for konto in konten:
        if konto not in verwaltet:
            continue
        try:
            with ibkr.fuer_konto(konto):
                snap = ibkr.account_snapshot()
        except Exception as exc:  # noqa: BLE001 - ein Konto haelt die anderen nicht auf
            log.warning("heartbeat: could not read account %s (%s).", mask_account(konto), exc)
            continue
        if snap.account != konto:
            continue
        out.append(
            snapshot_body(
                snap.cash,
                snap.equity,
                snap.currency,
                snap.positions,
                account=konto,
                fx_rate_usd=snap.fx_rate_usd,
                account_metrics=snap.metrics,
            )
        )
    return out


TERMINAL_STATES = {"filled", "cancelled", "rejected", "expired"}

# Order-Typen, bei denen ein Nicht-Zustandekommen normales Marktverhalten ist
# und kein Fehler: der Limitpreis wurde schlicht nicht erreicht.
# T1-365: `MOC` gehoert nicht hierher. Ein MOC hat kein Limit, das verfehlt
# werden koennte; am 2026-11-04 trug ein mitstorniertes MOC-Kind trotzdem
# `limit_not_reached`.
_LIMIT_ORDER_TYPES = {"LMT", "LOC"}

# ── T1-88b F4: die Abbildung der IBKR-Zustaende ──────────────────────────────
#
# Vorher kannte diese Tabelle fuenf von neun Werten. Die vier fehlenden waren
# ausgerechnet die, die einen LEBENDEN Auftrag beschreiben — der Widerruf des
# Phantom-Stornos vom 2026-08-13 (`PreSubmitted`, dann `Submitted`) lag also
# im Prozess vor und wurde stillschweigend weggeworfen.
#
# Ein lebender Auftrag muss die Plattform als `working` erreichen. Dann haelt
# ihr Riegel gegen Doppelauftraege von allein, ohne dass irgendwo eine zweite
# Sonderregel noetig waere.
# T1-120 — die Abbildung liegt jetzt in `order_vocabulary`.
#
# Sie stand hier, und `order_reconcile` fuehrte daneben eine Teilmenge mit dem
# Vermerk „wortgleich zur Abbildung in main._STATUS_MAP". Der Abgleich braucht
# seit T1-120 die volle Abbildung; eine dritte Kopie waere die Stelle gewesen,
# an der die drei auseinanderlaufen.
_STATUS_MAP = IBKR_TO_WIRE_STATUS

# Zustaende, die einen lebenden Auftrag beschreiben. Nur informativ fuer die
# Plattform — aber genau diese Information hat am 2026-08-13 gefehlt.
_LIVE_STATES = LIVE_WIRE_STATES

# ── T1-88b F2: welche Stornierung von IBKR kommt und welche erfunden ist ─────
#
# ib_insync setzt bei JEDEM Fehlercode ausserhalb seiner Warnliste
# `trade.orderStatus.status = Cancelled` — eine Zuweisung an ein
# Python-Objekt, ohne dass je ein `cancelOrder` ueber die Leitung geht
# (wrapper.py:1122-1134, `grep cancelOrder wrapper.py` ist leer).
#
# Am 2026-08-13 traf das den Hinweis 10349 ("Gueltigkeitsdauer auf DAY
# gesetzt"). Eine Sekunde spaeter meldete IBKR `PreSubmitted` und `Submitted`
# — der Auftrag hatte nie aufgehoert zu leben.
#
# Bewusst KEINE Ausnahmeliste fuer 10349. Die Fehlerklasse ist allgemein:
# jeder Code ausserhalb von ib_insyncs Warnliste loest dieselbe Kette aus, und
# welche Codes IBKR morgen ergaenzt, weiss hier niemand. Umgekehrt gedacht:
# eine Stornierung gilt nur dann sofort, wenn ihr Protokolleintrag sie als
# echte Stornierung ausweist.
#
#   202   Order cancelled — die regulaere Stornobestaetigung
#   10148 Auftrag konnte nicht storniert werden, weil bereits storniert
#   0     kein Fehler, also eine Zustandsmeldung von IBKR selbst
#
# T1-137: Liste und Begruendung stehen jetzt in `order_vocabulary`, weil der
# Abgleichslauf sie ebenfalls braucht. Hier nur noch der Name, unter dem der
# Rest dieses Moduls sie kennt.
_GENUINE_CANCEL_CODES = GENUINE_CANCEL_CODES

# ── T1-102 A: eine Ablehnung ist keine Warnung ───────────────────────────────
#
# Die Regel darueber liest jeden Fehlercode ausserhalb der Storno-Liste als
# "verdaechtig" und haelt den Auftrag im Zweifel fuer lebend. Fuer den Hinweis
# 10349 vom 2026-08-13 war das richtig — er ist eine Warnung, und der Auftrag
# lebte weiter.
#
# Am 2026-08-18 traf dieselbe Regel den Code 201:
#
#   Error 201, reqId 330: Order abgewiesen - Grund:Verfuegbare Mittel in
#   Basiswaehrung: 1037.11 USD Barmittel fuer diese und weitere offene Orders
#   benoetigt: 1418.40 USD
#
# 201 ist IBKRs Wort fuer "abgelehnt". Der Auftrag ist tot, und zwar auf
# Ansage. Die Nachbeobachtung las danach `Inactive`, bildete das auf `working`
# ab, und CRWD stand auf t1 als "AT BROKER" ueber einem Auftrag, den IBKR nie
# angenommen hat.
#
# T1-137: auch diese Liste steht jetzt in `order_vocabulary` — am 2026-08-31
# hat derselbe Code 201 vier Auftraege getroffen, und der zweite Meldeweg
# konnte ihn nicht sehen.
_REJECTION_CODES = REJECTION_CODES

# ── T1-103 G: die Liste war der Fehler, nicht ihre Laenge ────────────────────
#
# `_REJECTION_CODES = {201}` ist eine Positivliste, und eine Positivliste ueber
# fremde Fehlercodes ist immer unvollstaendig. Am 2026-08-19 traf es NBIS: TWS
# hat den Auftrag abgelehnt, der Code stand nicht in der Liste, und die Bridge
# meldete `cancelled`. Auf t1 stand danach „Cancelled" an einem Auftrag, den
# niemand storniert hatte — und die Wiederfreigabe war gesperrt, weil ein
# unbestaetigtes Ende den Riegel schliesst.
#
# Die Frage laesst sich auch andersherum stellen, und dann wird sie
# vollstaendig: WELCHE Codes bedeuten, dass der Auftrag noch lebt oder
# ordentlich storniert wurde? Das sind genau zwei Gruppen, und beide sind
# bekannt:
#
#   1. Die echten Stornobestaetigungen — `_GENUINE_CANCEL_CODES`, seit T1-88b.
#      Code 0 gehoert dazu: ein Protokolleintrag ohne Fehlercode ist ein
#      blosser Zustandswechsel.
#   2. Die Warnungen. IBKR dokumentiert den Block 2100–2199 als „Warning
#      Message"; sie beenden keinen Auftrag. Genau aus dieser Klasse stammt
#      der Vorfall vom 2026-08-13.
#
# Alles andere, was am Ende des Protokolls eines endgueltig toten Auftrags
# steht, ist eine Ablehnung. Diese Richtung ist auch die sichere: der Irrtum
# faellt auf `rejected` statt auf `cancelled`, und `rejected` ist der Zustand,
# der NICHTS beim Broker behauptet — er kann keinen zweiten Echtauftrag
# ausloesen, er gibt nur die Wiederfreigabe frei.
# T1-137: die Schwellen und die Liste stehen in `order_vocabulary`; hier nur
# die Namen, unter denen dieses Modul sie kennt.
_WARNING_CODE_MIN = WARNING_CODE_MIN
_WARNING_CODE_MAX = WARNING_CODE_MAX
_KNOWN_WARNING_CODES = KNOWN_WARNING_CODES
_is_warning_code = is_warning_code


# T1-137: der Rumpf steht in `order_vocabulary.rejection_reason_of`, weil der
# Abgleichslauf dieselbe Frage stellen muss. Der Name bleibt hier, weil beide
# Aufrufstellen dieses Moduls und die Zusicherungen ihn kennen.
rejection_reason = rejection_reason_of

# Wie lange eine verdaechtige Stornierung nachbeobachtet wird, bevor sie als
# echt gilt. Im Vorfall lag zwischen erfundenem `Cancelled` und echtem
# `Submitted` eine Sekunde; drei sind Reserve, ohne eine echte Stornierung
# spuerbar zu verzoegern.
CANCEL_CONFIRM_DELAY_S = 3.0

# dispatch_id → (trade, faellig_ab). Wird ausschliesslich aus der Hauptschleife
# und dem Rueckruf angefasst, beide auf demselben Thread (siehe Modulkopf) —
# das Schloss schuetzt gegen den Ausfuehrungs-Thread von ib_insync.
_PENDING_CANCEL_CHECKS: dict[str, tuple[Any, float]] = {}
_PENDING_CANCEL_LOCK = threading.Lock()


def _derive_reason_code(
    mapped: str, filled: float, order_type: str, trade: Any = None
) -> str | None:
    """Warum kam die Order NICHT zustande?

    `status` allein wirft Dinge zusammen, die für den Nutzer sehr
    Verschiedenes bedeuten: eine nicht erreichte Limit-Order ist Marktalltag,
    eine Ablehnung ist ein Problem. Ohne diese Unterscheidung steht am Ende
    des Tages nur "cancelled" in der Oberfläche und niemand weiss, ob etwas
    kaputt ist.

    T1-88b: `limit_not_reached` wurde bisher allein aus dem Ordertyp geraten.
    Am 2026-08-13 stand es an einem Auftrag, der sieben Stunden vor
    Boersenoeffnung storniert wurde — ein Limit, das nie eine Chance hatte,
    erreicht zu werden. Der Grund gilt jetzt nur noch, wenn der Auftrag
    ueberhaupt einmal am Markt war.

    ## T1-137 — das Protokoll schlaegt die Heuristik

    Am 2026-08-31 hat IBKR vier Auftraege wegen fehlender Deckung abgewiesen
    (Error 201). Beide Zweige darunter waren fuer sie falsch, und zwar
    unterschiedlich falsch: `cancelled_by_user` behauptet eine Handlung des
    Nutzers, die es nie gab, und `limit_not_reached` behauptet ein Limit, das
    nie eine Chance hatte — die Auftraege waren nie am Markt.

    ib_insync setzt bei jedem Fehlercode ausserhalb seiner Warnliste
    `orderStatus.status = 'Cancelled'` (wrapper.py:1122-1134), ohne dass je ein
    `cancelOrder` ueber die Leitung geht. `mapped` ist danach `cancelled`, und
    aus `mapped` allein laesst sich eine Ablehnung nicht mehr erkennen.

    Der Protokolleintrag traegt den Code, der den Zustand ausgeloest hat — die
    Frage ist also beantwortbar, sie wurde nur nicht gestellt. Sie steht
    deshalb VOR beiden Heuristiken: was IBKR gesagt hat, schlaegt, was sich aus
    Zustand und Ordertyp erraten laesst.
    """
    if mapped == "rejected":
        return "rejected_by_broker"
    if mapped in ("cancelled", "expired") and filled == 0:
        # T1-137 — zuerst das Protokoll fragen, dann erst raten.
        if trade is not None and rejection_reason(trade) is not None:
            return "rejected_by_broker"
        # T1-365 — ein Storno, an den IBKR einen Grund gehaengt hat, ist eine
        # Absage des Brokers. Am 2026-11-04 stand an PLTR (Breakout Hunter)
        # `limit_not_reached`, waehrend die 202 sagte: „Order would cross
        # related resting order." Der Verfall und der Storno von Hand tragen
        # eine 202 mit LEEREM Grund (T1-318) und landen hier nicht.
        if trade is not None and cancel_reason_of(trade) is not None:
            return "rejected_by_broker"
        if order_type in _LIMIT_ORDER_TYPES and _was_ever_live(trade):
            return "limit_not_reached"
        return "expired" if mapped == "expired" else "cancelled_by_user"
    return None


def _was_ever_live(trade: Any) -> bool:
    """Stand dieser Auftrag jemals am Markt?

    Ohne Auftrag keine Aussage — dann gilt die alte Annahme weiter, damit sich
    fuer die bestehenden Aufrufstellen nichts aendert.
    """
    if trade is None:
        return True
    entries = getattr(trade, "log", None) or []
    # T1-365 — nur `Submitted` heisst „liegt an der Boerse". `PreSubmitted`
    # heisst „IBKR hat angenommen und haelt zurueck" (z. B. ein OPG-Auftrag vor
    # 09:30 ET, Warning 399); dort konnte kein Limit verfehlt werden.
    return any(str(getattr(e, "status", "")) in _AT_EXCHANGE_STATES for e in entries)


_AT_EXCHANGE_STATES = frozenset({"Submitted", "PartiallyFilled"})


def _sum_commission(trade: Any) -> float | None:
    """Summe der Broker-Gebühren dieser Order, falls IBKR sie schon gemeldet hat.

    Menge mal Preis ist der Brutto-Betrag, nicht das, was das Konto verlassen
    hat. Die Gebühr kommt über den commissionReport der einzelnen Fills und
    trifft gelegentlich später ein als der Status — dann bleibt es None und
    die Plattform trägt nichts Falsches ein.
    """
    try:
        fills = getattr(trade, "fills", None) or []
        total = 0.0
        seen = False
        for f in fills:
            report = getattr(f, "commissionReport", None)
            value = getattr(report, "commission", None) if report else None
            if value is None:
                continue
            total += float(value)
            seen = True
        return total if seen else None
    except Exception:  # pragma: no cover - defensiv, nie handelskritisch
        return None


def _make_on_order_status(api: OrdertuneApiClient, dispatch_id_map: dict[int, str]):
    """Callback für ib_insync order-status-events → /orders/{id}/result.

    ib_insync fires orderStatusEvent MULTIPLE TIMES per order (submitted,
    working, partial, filled). We report only terminal transitions
    (filled/cancelled/rejected) — plus partials which are informational.
    Terminal-state idempotency via _REPORTED_TERMINAL set to prevent
    duplicate result_order calls if the same terminal event fires twice.
    """

    def on_status(trade: Any) -> None:
        raw = getattr(trade.orderStatus, "status", "")
        mapped = _STATUS_MAP.get(raw)
        if mapped is None:
            # T1-88b F4: nichts faellt mehr stillschweigend heraus. Ein
            # unbekannter Zustand ist entweder eine Ergaenzung der Bibliothek
            # oder ein Tippfehler in der Tabelle — beides will man sehen.
            log.warning(
                "Unknown IBKR order status %r — not reported. Please report "
                "this, the status table is incomplete.",
                raw,
            )
            return

        order_id = int(getattr(trade.order, "orderId", 0))
        with _DISPATCH_MAP_LOCK:
            dispatch_id = dispatch_id_map.get(order_id)
        if not dispatch_id:
            return

        # T1-477: `Inactive` nach einer Ablehnung ist die Leiche, nicht ein
        # lebender Auftrag. TWS meldet es unmittelbar nach Error 201; ohne
        # diesen Zweig loeschte die Zeile darunter die Nachpruefung, und die
        # Plattform las `working`, spaeter `unknown`.
        if raw == "Inactive" and explicit_rejection_of(trade) is not None:
            _forget_pending_cancel(dispatch_id)
            _report_status(api, dispatch_id, trade, "rejected")
            return

        # Lebt oder hat gefuellt: eine schwebende Storno-Nachbeobachtung ist
        # damit beantwortet und faellt weg.
        if mapped in _LIVE_STATES or mapped in ("filled", "partial"):
            _forget_pending_cancel(dispatch_id)

        # T1-88b F2: eine Stornierung ohne Stornobegruendung wird nicht sofort
        # geglaubt. Sie kann von ib_insync stammen statt von IBKR.
        if mapped == "cancelled" and not cancel_is_genuine(trade):
            _defer_cancel_check(dispatch_id, trade)
            return
        # T1-318: auch ein echter Storno wartet kurz, solange sein Grund fehlt.
        # Die 202 mit dem Grund kommt NACH dem Zustandswechsel (rund 0,2 s,
        # gemessen am 2026-10-16). Wer sofort meldet, meldet ohne Grund.
        if mapped == "cancelled" and cancel_reason_of(trade) is None:
            _defer_cancel_check(dispatch_id, trade, quiet=True)
            return

        _report_status(api, dispatch_id, trade, mapped)

    return on_status


def cancel_is_genuine(trade: Any) -> bool:
    """Stammt diese Stornierung von IBKR oder von ib_insync?

    Der letzte Protokolleintrag des Auftrags traegt den Code, der den Zustand
    ausgeloest hat. Steht dort eine echte Stornobestaetigung, ist die Sache
    klar. Steht dort irgendein anderer Fehlercode, hat ib_insync den Zustand
    selbst gesetzt (wrapper.py:1122-1134) und IBKR weiss nichts davon.

    Kein Protokolleintrag heisst: keine Begruendung, also nachbeobachten.
    Im Zweifel nicht glauben — ein zu frueh gemeldeter Storno oeffnet den
    Riegel der Plattform und kostet einen zweiten Echtauftrag.
    """
    entries = getattr(trade, "log", None) or []
    if not entries:
        return False
    code = getattr(entries[-1], "errorCode", None)
    return code in _GENUINE_CANCEL_CODES


def _defer_cancel_check(dispatch_id: str, trade: Any, *, quiet: bool = False) -> None:
    """Merkt eine Stornierung zur Nachbeobachtung vor.

    `quiet` (T1-318): ein echter Storno, der nur auf seinen Grund wartet. Er
    ist nicht verdaechtig und bekommt deshalb keine Warnung ins Protokoll.
    """
    with _PENDING_CANCEL_LOCK:
        if dispatch_id in _PENDING_CANCEL_CHECKS:
            return
        _PENDING_CANCEL_CHECKS[dispatch_id] = (
            trade,
            time.monotonic() + CANCEL_CONFIRM_DELAY_S,
        )
    if quiet:
        return
    entries = getattr(trade, "log", None) or []
    code = getattr(entries[-1], "errorCode", None) if entries else None
    log.warning(
        "Cancellation for dispatch %s arrived with error code %s instead of a "
        "cancel confirmation. That is the signature of a phantom cancel from "
        "ib_insync — holding the report for %.0fs and re-reading the state "
        "afterwards.",
        dispatch_id,
        code,
        CANCEL_CONFIRM_DELAY_S,
    )


def _forget_pending_cancel(dispatch_id: str) -> None:
    with _PENDING_CANCEL_LOCK:
        _PENDING_CANCEL_CHECKS.pop(dispatch_id, None)


def handle_deferred_cancels(
    api: OrdertuneApiClient,
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Loest die zurueckgehaltenen Stornierungen auf. Laeuft in der Hauptschleife.

    Der Auftrag ist derselbe Python-Gegenstand, den ib_insync fortschreibt —
    ein erneutes Lesen von `orderStatus.status` liefert also den inzwischen
    eingetroffenen echten Zustand. Genau der stand am 2026-08-13 eine Sekunde
    spaeter da und wurde nie angesehen.
    """
    faellig: list[tuple[str, Any]] = []
    with _PENDING_CANCEL_LOCK:
        for dispatch_id, (trade, deadline) in list(_PENDING_CANCEL_CHECKS.items()):
            if monotonic() >= deadline:
                faellig.append((dispatch_id, trade))
                del _PENDING_CANCEL_CHECKS[dispatch_id]

    for dispatch_id, trade in faellig:
        # T1-102 A: zuerst die Frage, ob IBKR ueberhaupt abgelehnt hat. Sie
        # schlaegt die Zustandsabbildung, weil ein `Inactive` nach einer
        # Ablehnung kein lebender Auftrag ist, sondern die Leiche.
        grund = rejection_reason(trade)
        if grund is not None:
            log.warning(
                "Re-check for dispatch %s: IBKR rejected this order — %s. "
                "Reporting it as rejected, not as alive.",
                dispatch_id,
                grund,
            )
            vorher = _vorher_gemeldet(dispatch_id)
            if should_report(dispatch_id, "rejected"):
                try:
                    api.result_order(
                        dispatch_id,
                        status="rejected",
                        reason_code="rejected_by_broker",
                        error_message=grund[:500],
                        broker_confirmed_end=True,
                    )
                except Exception as exc:
                    _meldung_zuruecknehmen(dispatch_id, "rejected", vorher)
                    log.warning(
                        "Could not report rejection for dispatch %s: %s",
                        dispatch_id,
                        exc,
                    )
            continue

        raw = getattr(trade.orderStatus, "status", "")
        mapped = _STATUS_MAP.get(raw)
        if mapped is None:
            log.warning(
                "Re-check for dispatch %s: unknown status %r, nothing "
                "reported.",
                dispatch_id,
                raw,
            )
            continue

        if mapped == "cancelled":
            log.info(
                "Re-check for dispatch %s: the order is still cancelled. "
                "Reporting it now.",
                dispatch_id,
            )
        else:
            log.warning(
                "Phantom cancel for dispatch %s resolved: IBKR reports %r. "
                "The order is alive — reporting %s, not cancelled.",
                dispatch_id,
                raw,
                mapped,
            )
        _report_status(api, dispatch_id, trade, mapped)


def rejection_outranks_cancel(trade: Any, mapped: str) -> str:
    """T1-137 — ein als storniert gemeldeter Auftrag, den IBKR abgelehnt hat.

    ib_insync macht aus jedem Fehlercode ausserhalb seiner Warnliste ein
    `Cancelled`. Steht im Protokoll eine Ablehnung, ist `cancelled` die
    schwaechere und falsche Aussage: der Nutzer hat nichts storniert.

    Nur bei `cancelled` und nur ohne Fuellung. Eine Ausfuehrung ist am Konto
    passiert und laesst sich durch keinen Protokolleintrag mehr zu einer
    Ablehnung machen.

    ## Warum das die sichere Richtung ist

    `rejected` behauptet NICHTS beim Broker — es ist der Zustand, bei dem
    feststeht, dass nichts hinausgegangen ist. Er kann keinen zweiten
    Echtauftrag ausloesen; er gibt die Wiederfreigabe frei, und das ist bei
    einer Ablehnung die vorgesehene Handlung. Dieselbe Begruendung steht seit
    T1-103 G im Kopf der Ablehnungserkennung.
    """
    if mapped != "cancelled":
        return mapped
    filled = float(getattr(getattr(trade, "orderStatus", None), "filled", 0) or 0)
    if filled != 0:
        return mapped
    return "rejected" if rejection_reason(trade) is not None else mapped


def _report_status(
    api: OrdertuneApiClient, dispatch_id: str, trade: Any, mapped: str
) -> None:
    """Meldet einen Zustand an die Plattform, wenn er eine neue Aussage ist."""
    # T1-137: die Umdeutung steht VOR der Rangfrage. Danach waere sie wirkungs-
    # los — `cancelled` gilt dann bereits als gemeldet, und die Rangfolge laesst
    # keinen zweiten Endzustand desselben Rangs mehr durch.
    mapped = rejection_outranks_cancel(trade, mapped)
    vorher = _vorher_gemeldet(dispatch_id)
    if not should_report(dispatch_id, mapped):
        return

    filled = float(getattr(trade.orderStatus, "filled", 0) or 0)
    avg_price = float(getattr(trade.orderStatus, "avgFillPrice", 0) or 0)
    order_type = str(getattr(trade.order, "orderType", "") or "")
    order_id = int(getattr(trade.order, "orderId", 0))

    # T1-96 B-2: der Nachweis reist mit.
    #
    # `cancel_is_genuine` unterscheidet seit T1-88b die Stornierung, die IBKR
    # gesetzt hat, von der, die ib_insync sich ausgedacht hat — und das
    # Ergebnis wurde bisher weggeworfen. Auf der Leitung stand nur
    # `status: "cancelled"`, und die Plattform musste daraus raten, ob das Ende
    # dieses Auftrags belegt ist. Ihr Riegel gegen Doppelauftraege haengt an
    # genau dieser Frage; ohne Antwort blieb er zu, und ein Signal ging
    # verloren.
    #
    # Nur bei `cancelled`. Fuer die anderen Endzustaende ist diese Pruefung
    # nicht gemacht, und ein Feld, das mehr behauptet als es geprueft hat,
    # waere derselbe Fehler in Gruen. Nichts gesendet heisst auf der Plattform
    # „keine Aussage", und keine Aussage laesst den Riegel zu.
    #
    # T1-137: `rejected` ist die eine Ausnahme, und sie ist geprueft. Es
    # entsteht auf diesem Weg nur ueber `rejection_outranks_cancel`, also nur
    # mit einer Ablehnung im Protokoll — und eine Ablehnung IST ein belegtes
    # Ende. Der Nachbeobachtungspfad sendet an derselben Stelle seit T1-102 A
    # `broker_confirmed_end=True`; ohne diesen Zweig haetten zwei Wege
    # denselben Sachverhalt verschieden belegt.
    if mapped == "cancelled":
        confirmed_end = cancel_is_genuine(trade)
    elif mapped == "rejected":
        confirmed_end = True
    else:
        confirmed_end = None

    reason_code = _derive_reason_code(mapped, filled, order_type, trade)
    # T1-137: eine Ablehnung bringt ihren Wortlaut mit. Bei den vier Zeilen vom
    # 2026-08-31 war `error_message` leer — die einzige handlungsrelevante
    # Auskunft (welcher Betrag fehlte) stand nur im Protokoll der Bridge und
    # erreichte die Plattform nie.
    fehlertext = rejection_reason(trade) if mapped == "rejected" else None
    # T1-318: ein Storno durch IBKR mit Begruendung bringt sie ebenfalls mit.
    # Am 2026-10-16 endeten zwei Eroeffnungsauftraege vor der Auktion, und
    # warum, stand nur hier im Protokoll.
    if mapped == "cancelled" and filled == 0:
        fehlertext = cancel_reason_of(trade)

    try:
        api.result_order(
            dispatch_id,
            status=mapped,
            # Diese Zahl trägt die Bestandsführung je Strategie. Ohne sie
            # weiss die Plattform nicht, wie viele Stücke einer Strategie
            # gehören, und ein späterer Exit verkauft die falsche Menge.
            fill_qty=filled,
            # 0.0 wäre eine Preisbehauptung für einen Handel, den es nicht
            # gab. Nichts gefüllt heisst: kein Preis.
            fill_price=avg_price if filled > 0 else None,
            commission_usd=_sum_commission(trade),
            filled_at=datetime.now(timezone.utc).isoformat(),
            reason_code=reason_code,
            error_message=fehlertext[:500] if fehlertext else None,
            broker_order_id=order_id or None,
            broker_confirmed_end=confirmed_end,
        )
        # T1-137: `path=event` benennt den unmittelbaren Zustandsbericht. Die
        # beiden Wege waren im Protokoll nicht auseinanderzuhalten, und genau
        # das hat die Diagnose des Befundes vom 2026-08-31 aufgehalten.
        log.info(
            "Result reported for dispatch %s: %s (filled=%s, confirmed_end=%s, "
            "reason=%s) [path=event]",
            dispatch_id,
            mapped,
            filled,
            confirmed_end,
            reason_code,
        )
    except Exception as exc:
        log.error("result_order failed for %s: %s", dispatch_id, exc)
        # Die Merkung zuruecknehmen, damit der naechste Versuch durchkommt.
        # T1-499: auf den Stand davor, nicht auf „nie gemeldet" — sonst fiele
        # die Rangfolge fuer diesen Auftrag weg.
        _meldung_zuruecknehmen(dispatch_id, mapped, vorher)


class Herzschlag:
    """T1-525 — der Herzschlag, der auch mitten in einem großen Stapel schlägt.

    Befund Owner 2026-12-16: 385 Orders nach „Release all" gingen in einem
    einzigen `_handle_pending`-Aufruf hinaus, rund 40 je Minute. Dieser Aufruf
    läuft im selben Thread wie der Herzschlag (siehe `run_loop`), und so kam
    von 12:39:23 bis 12:48:13 UTC kein einziger. Die Plattform zeigte die
    Bridge als „Not reporting", das Order Management „cannot see your
    portfolio" — während die Orders sichtbar eintrafen.

    Der Stapel ruft deshalb zwischen zwei Orders `wenn_faellig()`. Ist seit dem
    letzten Schlag ein Intervall vergangen, schlägt er hier, im selben Thread
    und zwischen zwei abgeschlossenen Orders — nie mitten in einer.

    `run_loop` ruft dasselbe Objekt. Hat der Stapel gerade geschlagen, wird
    der Aufruf aus der Schleife übersprungen; sonst kämen zwei Schläge kurz
    hintereinander.
    """

    def __init__(
        self,
        beat: Callable[[], None],
        *,
        interval_s: float = HEARTBEAT_INTERVAL_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._beat = beat
        self._interval_s = interval_s
        self._monotonic = monotonic
        self._letzter: float | None = None

    def __call__(self) -> None:
        if (
            self._letzter is not None
            and self._monotonic() - self._letzter < self._interval_s / 2
        ):
            return
        self._schlagen()

    def wenn_faellig(self) -> None:
        if (
            self._letzter is not None
            and self._monotonic() - self._letzter < self._interval_s
        ):
            return
        log.info("Large batch in progress — sending the heartbeat in between.")
        self._schlagen()

    def _schlagen(self) -> None:
        # Der Zeitpunkt VOR dem Schlag: ein langsamer Schlag soll den
        # nächsten nicht weiter hinausschieben als in `run_loop`.
        self._letzter = self._monotonic()
        self._beat()


def run_loop(
    ibkr: Any,
    heartbeat: Callable[[], None],
    pending: Callable[[], None],
    stop: threading.Event,
    *,
    on_tick: Callable[[], None] | None = None,
    market_hours: Callable[[], bool] = is_us_market_hours,
    tick_s: float = LOOP_TICK_S,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Der einzige Thread, der IBKR anfassen darf.

    Beide Aufgaben laufen hier, nicht in einem Zeitgeber — die Begruendung
    steht im Kopf dieses Moduls. Als eigene Funktion, damit die Zusicherungen
    sie ohne TWS gegen Attrappen fahren koennen; das ist die einzige Art, den
    Fehler von 0.3.0 dauerhaft festzunageln.

    Die naechste Faelligkeit wird NACH dem Aufruf gestellt, nicht davor. Sonst
    laesst ein HTTP-Aufruf, der laenger dauert als das Intervall, die Aufgabe
    sofort erneut feuern — und ein haengender Server wuerde die Schleife in
    eine Dauerschleife ziehen, statt sie nur zu verzoegern.
    """
    next_heartbeat = 0.0
    next_pending = 0.0

    while ibkr.is_connected() and not stop.is_set():
        # T1-88b F2: laeuft in JEDEM Durchgang, nicht nach Intervall. Eine
        # zurueckgehaltene Stornierung soll nach drei Sekunden aufgeloest sein
        # und nicht bis zum naechsten Abruf warten.
        if on_tick is not None:
            on_tick()

        if monotonic() >= next_heartbeat:
            heartbeat()
            next_heartbeat = monotonic() + HEARTBEAT_INTERVAL_S

        if monotonic() >= next_pending:
            pending()
            next_pending = monotonic() + (
                PENDING_INTERVAL_MARKET_S
                if market_hours()
                else PENDING_INTERVAL_OFF_S
            )

        # Pumpt die ib_insync-Schleife. Ein blosses time.sleep() wuerde hier
        # die Rueckmeldungen von IBKR aussperren.
        #
        # T1-251: und genau hier faellt der naechtliche TWS-Neustart herein.
        #
        # `run_loop` hatte zwei Ausgaenge — das Stopp-Signal und
        # `is_connected() == False`. Den zweiten hat der haeufigste
        # Verbindungsverlust nie genommen: bricht die Leitung WAEHREND des
        # Schlafs, wirft ib_insync `ConnectionError: Socket disconnect` aus
        # `util.sleep`, und die Ausnahme ging an der Schleifenbedingung vorbei,
        # durch `run_supervised` hindurch, aus `main` heraus — bis in den
        # Absturzdialog von PyInstaller.
        #
        # Damit war die gesamte Wiederverbindung aus T1-152d fuer den Fall,
        # fuer den sie gebaut wurde, unerreichbar. Der Riegel existierte, nur
        # auf dem anderen Weg.
        #
        # Gemessen beim Owner am 2026-09-28: die TWS startet sich taeglich neu,
        # die Bridge starb jedes Mal in einen Dialog, den auf einem VPS niemand
        # sieht — und blieb als Vorgang stehen, weshalb sich die alte Datei
        # nicht einmal loeschen liess.
        try:
            ibkr.sleep(tick_s)
        except (KeyboardInterrupt, SystemExit):
            # Eine Anweisung, kein Zustand — sie geht weiter nach oben.
            raise
        except BaseException as exc:  # noqa: BLE001 - siehe Begruendung
            # `BaseException` und nicht `Exception`: `asyncio.CancelledError`
            # erbt seit Python 3.8 von `BaseException`, und genau sie steht im
            # Rueckverfolgungsbericht des Owners in der OBERSTEN Zeile:
            #
            #     File "asyncio\tasks.py", line 605, in sleep
            #     asyncio.exceptions.CancelledError
            #
            # Mit `except Exception` waere dieser Riegel an dem Fall
            # vorbeigegangen, fuer den er gebaut ist. Die Zusicherung hat es
            # beim ersten Lauf gefunden — deshalb steht sie dort mit genau
            # dieser Ausnahme in der Liste.
            #
            # Ein Abbruch im Schlaf ist ein ZUSTAND, keine Anweisung. Er wird
            # behandelt wie `is_connected() == False`: die Schleife endet, und
            # der Aufseher darueber verbindet neu.
            log.warning(
                "The connection to TWS broke while waiting (%s: %s). Ending "
                "this session; the supervisor reconnects.",
                type(exc).__name__,
                exc,
            )
            return


# ── T1-152d: die Bridge kommt von allein zurueck ─────────────────────────────
#
# Am 2026-09-04 um 23:45:01 UTC schloss TWS die Verbindung — der naechtliche
# Zwangsneustart, den `rebuild_dispatch_map` weiter oben laengst beim Namen
# nennt. `run_loop` endete daraufhin, `main()` raeumte auf, und die Bridge war
# 15 Stunden weg, bis sie jemand von Hand startete.
#
# Die Wartezeiten wachsen und bleiben dann stehen. Gewartet wird VOR dem ersten
# Versuch: TWS braucht nach einem Neustart Zeit, und ein sofortiger Versuch
# waere eine heisse Schleife gegen einen Port, der noch niemandem gehoert.
RECONNECT_BACKOFF_S = (5.0, 10.0, 20.0, 30.0, 60.0)

# Nur der erste Fehlversuch und danach jeder zehnte wird protokolliert. Ein
# Wochenende mit ausgeschalteter TWS sind sonst rund 4.000 Zeilen ueber
# denselben Sachverhalt.
RECONNECT_LOG_EVERY = 10


def reconnect_forever(
    ibkr: Any,
    stop: threading.Event,
    *,
    backoff: tuple[float, ...] = RECONNECT_BACKOFF_S,
) -> bool:
    """Stellt die Verbindung wieder her. `True`, wenn sie steht.

    ## Warum ohne Obergrenze

    Eine Bridge, die nach n Versuchen aufgibt, braucht wieder einen Menschen —
    und genau das ist das Problem, das hier weggeht. Sie versucht es weiter,
    leise.

    ## Warum `stop.wait` und nicht `time.sleep`

    Ein Abbruchsignal waehrend einer Wartezeit muss sofort greifen. Mit
    `time.sleep(60)` bliebe es bis zu einer Minute liegen, und der Nutzer
    haette ein Fenster vor sich, das auf Strg-C nicht reagiert.
    """
    versuch = 0
    while not stop.is_set():
        if stop.wait(backoff[min(versuch, len(backoff) - 1)]):
            return False
        versuch += 1
        try:
            ibkr.connect()
        except Exception as exc:
            if versuch == 1 or versuch % RECONNECT_LOG_EVERY == 0:
                log.warning(
                    "Could not reconnect to IBKR (attempt %d): %s. Still "
                    "trying. Ordertune shows this Bridge as offline until the "
                    "connection is back, and no order is sent in the meantime.",
                    versuch,
                    exc,
                )
            continue
        log.info("Reconnected to IBKR after %d attempt(s).", versuch)
        return True
    return False


def run_supervised(
    ibkr: Any,
    *,
    heartbeat: Callable[[], None],
    pending: Callable[[], None],
    stop: threading.Event,
    on_tick: Callable[[], None] | None = None,
    on_reconnected: Callable[[], None] | None = None,
    on_disconnected: Callable[[], None] | None = None,
    loop: Callable[..., None] = run_loop,
    reconnect: Callable[..., bool] = reconnect_forever,
) -> None:
    """`run_loop`, aber ein Verbindungsverlust ist nicht das Ende.

    `run_loop` kennt genau zwei Gruende aufzuhoeren: das Stopp-Signal, oder die
    Verbindung ist weg. Der erste ist eine Anweisung, der zweite ein Zustand —
    und dieser Unterschied wurde bis 0.21.0 nirgends gemacht.

    `loop` und `reconnect` sind Argumente, damit die Zusicherungen den Aufseher
    ohne TWS fahren koennen. Im Betrieb stehen dort die Vorgaben.
    """
    while True:
        try:
            loop(
                ibkr, heartbeat=heartbeat, pending=pending, stop=stop, on_tick=on_tick
            )
        except BaseException as exc:  # noqa: BLE001 - siehe Begruendung
            # T1-251 — der zweite Riegel, und er faengt bewusst ALLES.
            #
            # Der erste sitzt in `run_loop` um den Schlaf. Dieser hier ist die
            # Zusage, die diese Funktion ueberhaupt gibt: **aus diesem Aufseher
            # faellt nichts heraus ausser dem Stopp.** Was hier durchginge,
            # endete auf einem VPS im Absturzdialog — ein Fenster, das niemand
            # sieht, vor einem Vorgang, der nicht mehr arbeitet und trotzdem
            # die Datei belegt.
            #
            # `BaseException` und nicht `Exception`: `asyncio.CancelledError`
            # erbt seit Python 3.8 von `BaseException`, und genau sie steht im
            # gemessenen Rueckverfolgungsbericht des Owners ganz oben.
            # `KeyboardInterrupt` und `SystemExit` gehen weiter — ein Strg-C
            # ist eine Anweisung, kein Zustand.
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            log.warning(
                "The session ended with %s: %s. Treating it as a lost "
                "connection and reconnecting.",
                type(exc).__name__,
                exc,
            )
        if stop.is_set():
            return
        log.warning(
            "Lost the connection to IBKR TWS/Gateway. This is what a nightly "
            "TWS restart looks like. Reconnecting."
        )
        # T1-251: VOR dem Warten, nicht danach. Die Wartezeiten wachsen bis auf
        # eine Minute je Versuch — in dieser Zeit stuende sonst eine Flaeche da,
        # die „TWS connected" behauptet, waehrend nichts verbunden ist.
        if on_disconnected is not None:
            try:
                on_disconnected()
            except Exception as exc:  # pragma: no cover - Beiwerk
                log.debug("Could not report the disconnect: %s", exc)
        if not reconnect(ibkr, stop):
            return
        if on_reconnected is not None:
            on_reconnected()


#: Der Name der Datei. WO sie liegt, beantwortet `paths.env_file()` — und das
#: ist seit T1-206 nicht mehr dasselbe wie „im Arbeitsverzeichnis".
ENV_FILE = paths.ENV_FILE_NAME


# ── T1-101 B-1: die vier Beruehrpunkte zum Cockpit ───────────────────────────
#
# Bewusst als vier kleine Funktionen und nicht als Objekt, das durch die
# Schleife gereicht wird: der Kern soll das Cockpit nicht kennen muessen. Jede
# von ihnen faengt alles ab, was schiefgehen kann. **Das Cockpit ist Beiwerk,
# die Schleife ist es nicht** — ein Fehler in der Anzeige darf nie einen
# Heartbeat kosten, und ein Heartbeat ist das Einzige, woran die Plattform
# erkennt, dass diese Bridge lebt.


def start_cockpit(
    argv: list[str],
    *,
    config: Any,
    version: str,
    fingerprint: str,
    log_file: Path | None,
    session_connected_at: datetime,
    write_access: Any,
    gateway_instead_of_tws: bool = False,
    stop_event: Any | None = None,
) -> Any | None:
    """Startet das Cockpit — ausser unter `--headless`."""
    if console.headless_requested(argv):
        return None
    try:
        from .cockpit import CockpitServer, CockpitState, StateStore
        from .cockpit import runfile

        store = StateStore(
            CockpitState(
                bridge_version=version,
                client_id=config.ibkr_client_id,
                gateway_host=config.ibkr_gateway_host,
                gateway_port=config.ibkr_gateway_port,
                fingerprint_prefix=fingerprint[:16],
                log_path=str(log_file) if log_file else "",
                api_base=str(config.ordertune_api_base),
                tws_connected=True,
                ordertune_ok=True,
                session_connected_at=session_connected_at.isoformat(),
                write_access=write_access.state,
                write_access_detail=write_access.detail,
                # T1-214 — der Hinweis gehoert auf die Flaeche und nicht nur
                # ins Protokoll. Ohne Konsole (T1-213) liest das Protokoll
                # ohnehin niemand im Vorbeigehen.
                gateway_instead_of_tws=gateway_instead_of_tws,
            )
        )
        from .cockpit import journal as journal_mod
        from .cockpit import window as window_mod
        from .logging_setup import LOG_FORMAT

        journal = journal_mod.attach(LOG_FORMAT)

        def diagnostics() -> dict[str, Any]:
            """T1-101 B-5 — was der Support braucht, ohne das, was er nicht darf.

            Kein Token, keine Connection-ID: „Copy diagnostics" landet als
            Naechstes in einem Chat oder einer E-Mail.
            """
            state, _ = store.get()
            return {
                "bridgeVersion": version,
                "endpoint": f"{config.ibkr_gateway_host}:{config.ibkr_gateway_port}",
                "clientId": config.ibkr_client_id,
                "fingerprintPrefix": fingerprint[:16],
                "logPath": str(log_file) if log_file else "",
                "apiBase": str(config.ordertune_api_base),
                "logLevel": config.log_level,
                "writeAccess": state.write_access,
                "lastHeartbeatAt": state.last_heartbeat_at,
                "failureCode": state.failure_code,
            }

        from .cockpit import SetupActions

        def _halten() -> None:
            """T1-223 — der Knopf. Er setzt eine Fahne und sonst nichts.

            Kein `ibkr.disconnect()`, kein `api.close()`, kein `sys.exit()`.
            Das Aufraeumen laeuft dort, wo es hingehoert: im `finally` der
            Schleife, nachdem der laufende Durchgang zu Ende ist — derselbe
            Grund, aus dem der Signalhandler es seit T1-152d so haelt.
            """
            log.info("Stop requested from the cockpit — finishing current tick.")
            store.update(stopping=True)
            if stop_event is not None:
                stop_event.set()

        server = CockpitServer(
            store,
            journal=journal,
            diagnostics=diagnostics,
            on_stop=_halten,
            setup=SetupActions(
                paths.env_file(),
                store=store,
                orders_in_flight=orders_in_flight,
                api_base=str(config.ordertune_api_base),
            ),
        )
        url = server.start()
        runfile.write(config.ibkr_client_id, url)
        # Das Tray-Symbol: woran man die fensterlose Bridge erkennt, auch wenn
        # das Fenster zu ist. Vor dem Fenster, damit es schon steht, wenn der
        # Nutzer das Fenster gleich wieder schliesst. Ausserhalb von Windows
        # gibt es keins.
        from .cockpit import tray as tray_mod

        server.tray = tray_mod.start_tray(
            read_state=lambda: store.get()[0],
            open_window=lambda: window_mod.open_window(url),
            on_stop=_halten,
            open_windows=server.windows.count,
        )
        stufe = window_mod.open_window(url)
        log.info("Cockpit window: %s", stufe)
        # T1-213 — „url_only" heisst: der Kern laeuft, und der Kunde hat keinen
        # Weg zu ihm. Bis zum 2026-09-23 stand die Adresse in der Konsole, und
        # das war ausreichend. Ohne Konsole ist es das nicht mehr.
        if stufe == "url_only" and console.dialog_wanted(argv):
            windows_ui.message_box(
                "The Ordertune Bridge is running, but no browser window could "
                f"be opened.\n\nOpen this address yourself:\n{url}",
                error=False,
            )
        return server
    except Exception as exc:
        log.warning("Cockpit could not start (the bridge keeps running): %s", exc)
        return None


def orders_for_cockpit() -> list[dict[str, Any]]:
    """T1-101 B-3 — was diese Bridge gerade ueber ihre Auftraege weiss.

    Quelle ist die lokale Ablage `_TRADES_BY_DISPATCH`. Sie ueberlebt einen
    Neustart, weil `rebuild_dispatch_map` sie aus dem Auftragsvermerk bei IBKR
    wieder aufbaut (T1-88c) — und sie traegt den Zustand, den IBKR **jetzt**
    meldet, nicht den, den die Plattform zuletzt gespeichert hat.

    Das Vokabular kommt aus T1-100 (D14): dieselben Worte wie im Order
    Management, damit nicht zwei Flaechen ueber dieselbe Sache verschieden
    reden. Ein abgelehnter Auftrag traegt IBKRs eigenen Wortlaut (T1-102, D16)
    — der Satz, der die Frage des Nutzers vollstaendig beantwortet und bisher
    nur im Protokoll stand.
    """
    with _DISPATCH_MAP_LOCK:
        paare = list(_TRADES_BY_DISPATCH.items())

    zeilen: list[dict[str, Any]] = []
    for dispatch_id, trade in paare:
        order = getattr(trade, "order", None)
        contract = getattr(trade, "contract", None)
        roh = _status_of_trade(trade)
        grund = rejection_reason(trade)
        zustand = "rejected" if grund else _STATUS_MAP.get(roh or "", roh)
        zeilen.append(
            {
                "dispatchId": dispatch_id,
                # T1-416: offen bei IBKR oder heute erledigt — die Seite trennt
                # beides wie das Order Management („Pending at your broker").
                "open": zustand not in TERMINAL_STATES,
                "symbol": getattr(contract, "symbol", None) or "?",
                "action": getattr(order, "action", None) or "?",
                "qty": getattr(order, "totalQuantity", None),
                "status": order_vocabulary.label(zustand),
                "reason": grund,
                # T1-416: wozu der Auftrag gehoert, zu welchem Preis und unter
                # welcher Bedingung er steht.
                **order_details.describe(dispatch_id, trade),
            }
        )
    zeilen.sort(key=lambda z: (str(z["symbol"]), str(z["dispatchId"])))
    return zeilen


def _status_of_trade(trade: Any) -> str | None:
    return getattr(getattr(trade, "orderStatus", None), "status", None)


def orders_in_flight() -> bool:
    """T1-101 C-5 — ist gerade ein Auftrag unquittiert unterwegs?

    Der Riegel vor dem Speichern: eine geaenderte Client-ID oder ein
    geaenderter Port waehrend eines lebenden Auftrags heisst beim naechsten
    Start, dass die Verbindung ihn nicht mehr findet.
    """
    with _DISPATCH_MAP_LOCK:
        trades = list(_TRADES_BY_DISPATCH.values())
    return any(
        _STATUS_MAP.get(_status_of_trade(t) or "", "") in _LIVE_STATES for t in trades
    )


# Wie oft der Assistent nachsieht, ob `bridge.env` inzwischen ladbar ist.
SETUP_POLL_S = 2.0


def run_setup_cockpit(
    failure: failures.Failure,
    env_path: Path,
    argv: list[str],
    *,
    fertig: Callable[[], bool] | None = None,
) -> bool:
    """T1-101 C-1 / D3 — die Oberflaeche startet vor der Konfiguration.

    Bis hierher endete der Start bei einer fehlenden oder kaputten
    `bridge.env` mit `return 1`. Ein Fenster, das nur erscheint, wenn schon
    alles funktioniert, loest aber nichts — es muss genau dann da sein, wenn
    nichts funktioniert.

    Deshalb dreht sich die Reihenfolge: Fenster hoch, Assistent, und erst wenn
    die Datei ladbar ist, geht es weiter. Der Rueckgabewert sagt, ob es
    weitergeht.

    Der Assistent geht nur auf, wenn auch jemand da ist, der etwas eintraegt —
    dieselbe Bedingung wie beim Halt aus A-1. Sonst waere es kein Assistent,
    sondern ein haengender Vorgang.

    ## T1-181: `fertig` — worauf gewartet wird

    Beim ersten Start ist die Frage „laedt die Datei ueberhaupt". Nach einem
    Widerruf ist sie eine andere: die Datei laedt einwandfrei, sie ist nur
    wertlos. Gewartet wird dann darauf, dass die Zugangsdaten sich AENDERN.

    Ohne diese Unterscheidung kehrte der Assistent im zweiten Fall sofort
    zurueck — die Vorgabe waere schon beim ersten Durchgang erfuellt.
    """
    if fertig is None:
        def fertig() -> bool:
            try:
                load_config()
            except Exception:  # noqa: BLE001 - jede Ursache heisst hier dasselbe
                return False
            return True
    if not console.setup_wanted(argv):
        return False

    try:
        from .cockpit import CockpitServer, CockpitState, SetupActions, StateStore
        from .cockpit import runfile
        from .cockpit import window as window_mod

        store = StateStore(
            CockpitState(
                bridge_version=__version__,
                setup_mode=True,
                failure_code=failure.code,
                failure_headline=failure.headline,
                failure_detail=list(failure.detail),
                # T1-184: der Assistent ist die EINE Flaeche, auf der der
                # Kopplungsknopf steht — hier gilt `action_paired`.
                #
                # Die beiden anderen Flaechen behalten `action`: der gerahmte
                # Konsolen-Abbruch und die Karte im laufenden Cockpit. Dort
                # gibt es keinen Knopf, auf den sich ein Text zurueckziehen
                # koennte, und der Verweis auf die Website ist die einzig
                # moegliche Antwort.
                #
                # `or failure.action` ist kein Vorsichtsschnoerkel: jede
                # Stoerung ausserhalb von `RENEWABLE_AUTH_CODES` hat keinen
                # Assistenten-Text, und sollte eine davon je hier landen, ist
                # der ausfuehrliche Text besser als ein leeres Feld.
                failure_action=list(failure.action_paired or failure.action),
            )
        )
        server = CockpitServer(
            store, setup=SetupActions(env_path, store=store)
        )
        url = server.start()
        runfile.write(0, url)
        window_mod.open_window(url)
        print(f"\n  A setup window has opened: {url}\n", flush=True)
    except Exception as exc:
        log.debug("Setup cockpit could not start: %s", exc)
        return False

    try:
        while True:
            time.sleep(SETUP_POLL_S)
            if not fertig():
                continue
            log.info("bridge.env is usable now — continuing startup.")
            return True
    except KeyboardInterrupt:
        return False
    finally:
        server.stop()
        runfile.remove(0)


def report_heartbeat(
    cockpit: Any | None,
    tws_connected: bool,
    snap: Any | None,
    error: Exception | None = None,
    api_base: str | None = None,
    write_access: Any | None = None,
) -> None:
    """Traegt das Ergebnis eines Herzschlags in den Zustandsblock."""
    if cockpit is None:
        return
    try:
        changes: dict[str, Any] = {
            "last_heartbeat_at": datetime.now(timezone.utc).isoformat(),
            "tws_connected": tws_connected,
            "ordertune_ok": snap is not None,
            # Ohne Verbindung ist die Ablage nicht leer, sondern ohne Aussage.
            "orders": orders_for_cockpit() if tws_connected else None,
        }
        # T1-405: der Zugriff bei jedem Takt, nicht nur beim Start. So heilt
        # die Anzeige auch, wenn eine Sitzung ohne `report_reconnect` neu
        # beginnt, und eine Nachmessung erscheint binnen einer Minute.
        if write_access is not None and tws_connected:
            changes.update(
                write_access=write_access.state,
                write_access_detail=write_access.detail,
            )
        # B-4: dieselbe Zuordnung wie beim Start, damit Konsole und Flaeche
        # ueber dieselbe Stoerung dasselbe sagen (E-6).
        if error is not None:
            f = failures.classify_handshake_error(error, api_base)
            changes.update(
                failure_code=f.code,
                failure_headline=f.headline,
                failure_detail=list(f.detail),
                failure_action=list(f.action),
            )
        elif snap is not None:
            changes.update(
                failure_code=None,
                failure_headline=None,
                failure_detail=[],
                failure_action=[],
            )
        if snap is not None:
            changes.update(
                cash=snap.cash,
                equity=snap.equity,
                currency=snap.currency,
                positions=snap.positions,
                # T1-99 woertlich: die Positionsliste ist die einzige Quelle
                # dafuer, ob ueberhaupt eine Depotauskunft vorliegt. `None`
                # heisst „noch nichts gehoert", nicht „nichts im Depot".
                account_known=snap.positions is not None,
                account_masked=mask_account(getattr(snap, "account", None)),
            )
        cockpit.store.update(**changes)
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Cockpit state update failed: %s", exc)


def report_poll(cockpit: Any | None) -> None:
    if cockpit is None:
        return
    try:
        cockpit.store.update(
            last_pending_poll_at=datetime.now(timezone.utc).isoformat()
        )
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Cockpit state update failed: %s", exc)


def report_reconnect(
    cockpit: Any | None,
    session_connected_at: datetime,
    write_access: Any | None = None,
) -> None:
    """T1-152d — nach einer Wiederverbindung beginnt eine neue Sitzung.

    Ohne das stuende im Zustandsblock weiterhin der Zeitpunkt der ersten
    Verbindung des Tages. Bei einer Bridge, die eine naechtliche Trennung
    ueberlebt, waere das die falsche Auskunft an genau der Stelle, an der
    jemand nachsieht, ob sie die Nacht ueberstanden hat.
    """
    if cockpit is None:
        return
    try:
        changes: dict[str, Any] = {
            "session_connected_at": session_connected_at.isoformat(),
            "tws_connected": True,
        }
        # T1-405 — der Befund der NEUEN Sitzung.
        #
        # `report_disconnect` setzt den Zugriff auf „unknown", und `connect()`
        # misst ihn beim Neuverbinden neu. Bis 0.35.1 schrieb diese Funktion
        # das Ergebnis nicht zurueck: nach jedem naechtlichen TWS-Neustart
        # stand „Order access unknown" im Fenster, bis jemand die Bridge neu
        # startete. Auf mehreren Kunden-VPS so gesehen (2026-11-13).
        if write_access is not None:
            changes.update(
                write_access=write_access.state,
                write_access_detail=write_access.detail,
            )
        cockpit.store.update(**changes)
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Cockpit state update failed: %s", exc)


def report_disconnect(cockpit: Any | None) -> None:
    """T1-251 — waehrend die Bridge neu verbindet, sagt sie das auch.

    Bis hierher gab es nur die Gegenrichtung (`report_reconnect`). Verlor die
    Bridge die Leitung, blieb auf der Flaeche stehen, was zuletzt gegolten
    hatte: TWS verbunden, Konto da, Auftragszugriff erlaubt. Bei einer Trennung
    von Sekunden faellt das nicht auf; beim naechtlichen Neustart der TWS steht
    es minutenlang da und behauptet etwas, das nicht mehr stimmt.

    Genau die Klasse, die dieses Projekt mehrfach eingesammelt hat: **eine
    Meldung darf nicht behaupten, was sie nicht sieht.**

    Der Wert bleibt bewusst grob — verbunden ja/nein. Ein Fortschrittsbalken
    ueber Wiederverbindungsversuche waere eine Genauigkeit, die niemandem hilft:
    zu tun ist ohnehin nichts, die Bridge kommt von allein zurueck.
    """
    if cockpit is None:
        return
    try:
        cockpit.store.update(
            tws_connected=False,
            account_known=False,
            write_access="unknown",
        )
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Cockpit state update failed: %s", exc)


def stop_cockpit(cockpit: Any | None, client_id: int) -> None:
    if cockpit is None:
        return
    try:
        from .cockpit import runfile

        cockpit.stop()
        runfile.remove(client_id)
    except Exception as exc:  # pragma: no cover - defensiv
        log.debug("Cockpit shutdown failed: %s", exc)


def _abort(
    failure: failures.Failure,
    log_file: Path | None,
    argv: list[str],
) -> int:
    """T1-101 A-1 — der eine Ausgang fuer jeden Startfehler.

    Bis 0.7.0 hatte jede der drei Abbruchstellen ihre eigene Ausgabe, und keine
    ueberlebte den Doppelklick: gebaut wird mit `--console`, und Windows
    schliesst das Fenster zusammen mit dem Vorgang. Hier laeuft alles zusammen:
    gerahmter Klartext nach `stderr`, eine Zeile ins Protokoll fuer den Support,
    und erst danach das Warten — damit die Meldung noch da ist, wenn jemand
    hinsieht.

    Der Rueckgabewert bleibt 1, wie vorher an allen drei Stellen.
    """
    print(
        failures.render(failure, str(log_file) if log_file else None),
        file=sys.stderr,
        flush=True,
    )
    if log_file is not None:
        # Nur Kennung und Satz, nicht der ganze Block: die Wurzel haengt an der
        # Konsole, sonst stuende alles doppelt auf dem Bildschirm.
        log.error("Startup aborted (%s): %s", failure.code, failure.headline)
    # T1-213 B — das Meldungsfenster tritt an die Stelle des wartenden
    # Konsolenfensters.
    #
    # Unter `--headless` ausdruecklich NICHT: ein Dialog, den niemand
    # wegklicken kann, ist genau der haengende Vorgang, gegen den die Zusage
    # des Dauerbetriebs gebaut ist.
    if console.dialog_wanted(argv):
        windows_ui.message_box(_meldungstext(failure, log_file))
    console.hold(argv)
    return 1


def _protokoll_fuer_startfehler(failure: failures.Failure) -> Path | None:
    """T1-213 — eine Spur hinterlassen, bevor der Start ueberhaupt begonnen hat.

    ## Der Befund

    Scheitert die Konfiguration, bricht `main()` ab, **bevor** `setup_logging`
    laeuft — der Protokollordner gehoert zum Umzug aus T1-176 und wird erst
    danach eingerichtet. Bis zum 2026-09-23 war das folgenlos: der gerahmte
    Block stand in der Konsole, und wer ihn brauchte, konnte ihn lesen.

    Ohne Konsole hinterlaesst genau dieser Fall **nichts**. Keine Zeile, keine
    Datei, kein Ort, an dem der Support nachsehen koennte — bei der haeufigsten
    Stoerung ueberhaupt, der fehlenden oder verbrauchten `bridge.env`.

    Deshalb wird das Protokoll hier nachgeholt. Der Aufruf ist unbedenklich:
    er geschieht ausschliesslich auf dem Abbruchweg, also nie zusammen mit dem
    regulaeren `setup_logging` weiter unten — zwei Datei-Handler auf derselben
    Datei waeren jede Zeile doppelt.

    Scheitert auch das, kommt `None` zurueck. Ein Fehler beim Festhalten eines
    Fehlers darf den Ausgang nicht noch einmal verdecken.
    """
    try:
        paths.migrate_legacy()
        log_file = setup_logging()
        log.error("Startup aborted (%s): %s", failure.code, failure.headline)
        for zeile in failure.detail:
            log.error("  %s", zeile)
        return log_file
    except Exception as exc:  # noqa: BLE001 - defensiv, siehe Docstring
        log.debug("Could not set up logging for the startup failure: %s", exc)
        return None


def _meldungstext(failure: failures.Failure, log_file: Path | None) -> str:
    """Der Text des Meldungsfensters: Ueberschrift, Rat, Protokollpfad.

    Bewusst nicht der gerahmte Block aus `failures.render` — der ist fuer eine
    Konsole mit fester Zeichenbreite gesetzt und saehe in einem Dialog wie ein
    Unfall aus.

    Der Protokollpfad stammt aus DERSELBEN Quelle wie die Datei selbst
    (`setup_logging` gibt ihn zurueck, T1-101 A-4). Ihn hier ein zweites Mal
    herzuleiten waere die Sorte Doppelspur, die in diesem Projekt schon
    mehrfach auseinandergelaufen ist.
    """
    teile = [failure.headline]
    if failure.detail:
        teile.append("\n".join(failure.detail))
    if failure.action:
        teile.append("\n".join(failure.action))
    if log_file is not None:
        teile.append(f"Log file:\n{log_file}")
    return "\n\n".join(t for t in teile if t)


def _handshake_or_none(
    api: OrdertuneApiClient,
    fingerprint: str,
    managed_accounts: list[str] | None = None,
) -> tuple[OrdertuneApiClient, Exception | None]:
    """Den Handschlag versuchen und den Fehler zurueckgeben statt ihn zu werfen.

    Der Aufrufer entscheidet, ob daraus ein Abbruch wird oder ein Assistent.
    """
    try:
        # T1-276: die Depotliste reist schon im Handschlag mit — er liegt VOR
        # dem ersten Herzschlag, und ohne diese Stelle waere die Depotzahl in der
        # ersten Minute jeder Verbindung unbekannt. Dieselbe Ueberlegung, aus der
        # T1-176 C die Faehigkeiten hierher gezogen hat.
        api.handshake(
            capabilities=IBKR_CAPABILITIES,
            managed_accounts=managed_accounts,
        )
        log.info("Handshake successful — Bridge is active.")
        return api, None
    except Exception as exc:  # noqa: BLE001 - die Zuordnung macht `failures`
        return api, exc


def _token_changed(alter_token: str) -> bool:
    """Stehen inzwischen ANDERE Zugangsdaten in der Datei?

    Nicht „laedt sie": das tut sie die ganze Zeit. Nach einem Widerruf ist der
    Fortschritt genau dieser Unterschied.
    """
    try:
        return load_config().ordertune_bridge_token != alter_token
    except Exception:  # noqa: BLE001 - halb geschriebene Datei, gleich nochmal
        return False


def main() -> int:
    r"""Der eine Einstieg — und er wirft nichts.

    ## Der Fehler, aus dem das entstanden ist (T1-251)

    Owner-Befund 2026-09-28. Die TWS startet sich taeglich selbst neu. Jedes Mal
    stand danach auf dem Windows-VPS dieses Fenster:

        Failed to execute script 'launcher' due to unhandled exception:
        Socket disconnect

        File "ordertune_bridge_ibkr\main.py", line 2091, in run_loop
        File "ordertune_bridge_ibkr\ibkr_client.py", line 710, in sleep
        ConnectionError: Socket disconnect

    Drei Folgen, und die dritte ist die unangenehmste:

      1. Die Bridge war weg, bis jemand sich auf den VPS verband und sie von
         Hand startete — obwohl die Wiederverbindung seit T1-152d gebaut ist.
      2. Der Dialog ist **modal**. Auf einem Server sieht ihn niemand, also
         klickt ihn niemand weg, also bleibt der Vorgang stehen — im
         Taskmanager sichtbar, ohne zu arbeiten.
      3. Weil der Vorgang steht, **laesst sich die EXE nicht loeschen**. Der
         Owner musste vor jedem Fassungswechsel erst in den Taskmanager. Genau
         die Beobachtung, die wie ein eigener Fehler aussah und keiner war.

    ## Was dieser Rahmen zusagt

    Aus `main` kommt eine Zahl, nie eine Ausnahme. Ein unerwarteter Fehler wird
    protokolliert, dem Nutzer in der Sprache dieses Programms gesagt — und der
    Vorgang **endet**. Ein endender Vorgang gibt die Datei frei; ein Dialog tut
    das nicht.

    Der Rahmen ersetzt keine Behandlung. Der Verbindungsverlust gehoert in
    `run_supervised` und wird dort behandelt; was hier ankommt, ist per
    Definition etwas, mit dem niemand gerechnet hat.
    """
    try:
        return _main()
    except (KeyboardInterrupt, SystemExit):
        # Eine Anweisung, kein Zustand. Strg-C soll sich wie Strg-C verhalten.
        raise
    except BaseException as exc:  # noqa: BLE001 - der Rahmen faengt alles
        return _unerwartetes_ende(exc)


def _unerwartetes_ende(exc: BaseException) -> int:
    """Protokollieren, sagen, beenden. In dieser Reihenfolge.

    Das Protokoll zuerst: es ist das Einzige, was einen Neustart ueberlebt und
    das Einzige, was der Support spaeter lesen kann. Die Anzeige danach und
    bewusst abgefangen — ein Fehler beim Anzeigen eines Fehlers darf den Ausgang
    nicht noch einmal verdecken.
    """
    try:
        log.critical(
            "Bridge stopped on an unexpected error (pid %s).",
            os.getpid(),
            exc_info=exc,
        )
    except Exception:  # pragma: no cover - defensiv
        pass

    text = (
        f"{type(exc).__name__}: {exc}\n\n"
        "The Bridge has stopped. It is safe to start it again.\n"
        "If this keeps happening, send the log file to Ordertune."
    )
    try:
        print(f"\nOrdertune Bridge stopped on an unexpected error.\n{text}",
              file=sys.stderr, flush=True)
    except Exception:  # pragma: no cover - fensterlos gebaut, kein stderr
        pass
    try:
        windows_ui.message_box(text, "Ordertune Bridge")
    except Exception:  # pragma: no cover - defensiv
        pass
    return 1


def _main() -> int:
    argv = sys.argv[1:]

    # T1-213 D-1 — der Owner holt sich die Konsole zurueck.
    #
    # Als Allererstes und vor jeder Ausgabe: die EXE wird fensterlos gebaut,
    # `sys.stdout` steht dann auf `None`, und alles, was vor diesem Aufruf
    # geschrieben wuerde, waere verloren. Auch `setup_logging` weiter unten
    # fragt den Kanal ab — er muss bis dahin stehen.
    if windows_ui.console_requested(argv):
        windows_ui.allocate_console()

    # Aufgeloest, bevor irgendetwas schiefgeht: bei einem Doppelklick ist das
    # Arbeitsverzeichnis nicht zwingend der Ordner der EXE, und „Datei nicht
    # gefunden" ohne Suchort ist keine Auskunft.
    # T1-206 — neben dem Programm, nicht im Arbeitsverzeichnis.
    #
    # Aufgeloest, bevor irgendetwas schiefgeht: „Datei nicht gefunden" ohne
    # Suchort ist keine Auskunft. Die Begruendung, warum der Ort nicht mehr die
    # CWD ist, steht bei `paths.env_file()`.
    env_path = paths.env_file()

    # T1-206 B — die Kopplung ueber die Konsole, vor dem Laden der Datei.
    #
    # Die Reihenfolge ist der ganze Punkt: `--pair` ist genau dafuer da, dass
    # es noch KEINE Zugangsdaten gibt. Stuende es hinter `load_config`, liefe
    # der Kunde erst in den Konfigurationsfehler, den er mit diesem Schalter
    # gerade beheben will.
    #
    # Danach geht der Start normal weiter — `--pair` ist keine zweite
    # Betriebsart, sondern eine zweite Anzeige an derselben Weiche, an der
    # sonst der Assistent wartet (T1-206 Entscheidung 2).
    if pair_requested(argv):
        pair_code = run_pairing(env_path)
        if pair_code != 0:
            return pair_code

    try:
        config = load_config()
    except Exception as exc:
        failure = failures.classify_config_error(
            exc, str(env_path), env_path.exists()
        )
        # T1-101 C-1 / D3: erst der Assistent, dann der Abbruch. Der gerahmte
        # Block steht trotzdem in der Konsole — wer ohne Fenster arbeitet, soll
        # dieselbe Auskunft bekommen.
        print(failures.render(failure), file=sys.stderr, flush=True)
        if not run_setup_cockpit(failure, env_path, argv):
            # T1-213 B — hier ist das Cockpit NICHT aufgegangen. Ohne Konsole
            # saehe der Kunde an dieser Stelle gar nichts: kein Fenster, keine
            # Zeile, ein Vorgang, der sich sofort beendet. Genau der Zustand,
            # der „ich klicke drauf und es passiert nichts" erzeugt.
            notfall_log = _protokoll_fuer_startfehler(failure)
            if console.dialog_wanted(argv):
                windows_ui.message_box(_meldungstext(failure, notfall_log))
            console.hold(argv)
            return 1
        try:
            config = load_config()
        except Exception as zweiter:
            return _abort(
                failures.classify_config_error(
                    zweiter, str(env_path), env_path.exists()
                ),
                None,
                argv,
            )

    # T1-176 B: die Zustandsdateien liegen ab jetzt am Nutzerprofil und nicht
    # mehr im Arbeitsverzeichnis. Der Umzug muss VOR `setup_logging` laufen,
    # weil der Protokollordner selbst dazugehoert — deshalb sammelt er seine
    # Meldungen ein, statt sie zu schreiben.
    umzugsmeldungen = paths.migrate_legacy()
    paths.ensure_readme()

    # T1-206 — „liegt da, was ich erwarte?", beantwortet ohne Umweg.
    #
    # Hier und nicht spaeter: die Frage haengt an der Platte, nicht an der
    # TWS und nicht an der Plattform. Ein Pruefbefehl, der eine laufende
    # Verbindung braucht, waere beim Einrichten ausgerechnet dann nicht zu
    # haben, wenn er gebraucht wird.
    #
    # Der Ausgangscode traegt den Befund: 0 heisst „das Archiv taugt als
    # Quelle". Damit laesst sich der Schritt in eine Einrichtungsroutine
    # haengen, statt einen Satz lesen zu muessen.
    if trade_reports.check_requested(argv):
        for zeile in trade_reports.check_bericht(config.tws_export_dir):
            print(zeile, flush=True)
        return 0 if trade_reports.pruefe(config.tws_export_dir or "").ok else 1

    log_file = setup_logging(level=config.log_level)
    log.info("Log file: %s", log_file)
    for stufe, zeile in umzugsmeldungen:
        log.log(logging.WARNING if stufe == "warning" else logging.INFO, "%s", zeile)

    # T1-206 C — die Ablage einmal anfassen, bevor Geld im Spiel ist.
    #
    # Der `SubmittedStore` merkt eine nicht schreibbare Ablage erst beim ersten
    # Auftrag, und dann steht die Warnung mitten in einem Vorgang, den niemand
    # mitliest. Hier kostet sie einen Schreib- und einen Loeschvorgang.
    #
    # WARNING und nicht ERROR, und der Handel laeuft weiter: die Haltung des
    # Speichers bleibt gueltig, ein schreibgeschuetztes Verzeichnis haelt den
    # Handel nicht an. Es soll nur niemand behaupten koennen, es sei still
    # geschehen. Die Zeilen landen ueber den Wurzel-Handler zugleich im
    # Cockpit-Journal.
    ablage_rang, ablage_grund = paths.probe_writable()
    if ablage_rang != paths.ABLAGE_SCHREIBBAR:
        for zeile in paths.writability_warning(ablage_grund):
            log.warning("%s", zeile)

    log.info("ordertune-bridge-ibkr v%s starting up", __version__)

    if config.update_check_enabled:
        emit_update_warning_if_any(__version__)

    fingerprint = compute_fingerprint()
    log.info("Hardware fingerprint: %s...", fingerprint[:16])

    # T1-222 — laeuft hier schon eine?
    #
    # VOR dem IBKR-Verbindungsversuch, und das ist der ganze Punkt: sonst
    # kollidiert der zweite Start auf der Client-ID, und aus einem
    # Socket-Fehler wird geraten. Gemessen am 2026-09-23 sah der Nutzer dann
    # „'Enable ActiveX and Socket Clients' is off in TWS" — eine Einstellung,
    # die in Ordnung war.
    #
    # Die Auskunft lag die ganze Zeit bereit: `cockpit/runfile.py` schreibt bei
    # jedem Start Adresse und Prozesskennung. Gelesen hat sie nur nie jemand.
    # Erst hier importiert, nicht oben: `cockpit/__init__.py` zieht Server und
    # Aktionen mit, und die haben in einem `--headless`-Lauf nichts zu suchen.
    # Dasselbe Muster wie bei `start_cockpit` und `run_setup_cockpit`.
    from .cockpit import runfile as runfile_mod

    laeuft_bereits = runfile_mod.laufende_instanz(config.ibkr_client_id)
    if laeuft_bereits is not None:
        stoerung = failures.bridge_laeuft_bereits(laeuft_bereits)
        log.warning("%s Its window: %s", stoerung.headline, laeuft_bereits)
        if not console.headless_requested(argv):
            # Wer zweimal klickt, will die Bridge SEHEN. Also dasselbe Fenster
            # wie beim regulaeren Start, nicht bloss eine Meldung.
            from .cockpit import window as window_mod

            window_mod.open_window(laeuft_bereits)
            if console.dialog_wanted(argv):
                windows_ui.message_box(
                    _meldungstext(stoerung, log_file), error=False
                )
        # Ausgangscode 0, und das ist eine Entscheidung: der gewuenschte
        # Zustand — „eine Bridge laeuft" — ist hergestellt. Eine 1 braechte
        # eine geplante Aufgabe oder IBC dazu, es sofort wieder zu versuchen,
        # in einer Schleife, die nie endet.
        return 0

    ibkr = IbkrClient(
        host=config.ibkr_tws_host,
        port=config.ibkr_tws_port,
        client_id=config.ibkr_client_id,
    )

    # T1-214 — laeuft die Bridge an einem IB Gateway?
    #
    # Entschieden am eingetragenen Port, nicht an einer Nachfrage: die IBKR-API
    # verraet nicht, welches der beiden Programme am anderen Ende sitzt. Der
    # Port ist der beste verfuegbare Anhaltspunkt und eine reine Ableitung.
    #
    # Das hier ist ein HINWEIS und keine Sperre. Wer heute auf dem Gateway
    # handelt, handelt morgen weiter; ihm fehlt der Ausfallschutz, nicht die
    # Ausfuehrung. Ein Riegel, der den Kunden haerter trifft als das Problem,
    # ist keine Verbesserung.
    auf_gateway = config.ibkr_tws_port in {p for p, _ in port_probe.GATEWAY_PORTS}
    if auf_gateway:
        log.warning(
            "%s Port %d is an IB Gateway port. Trading works; recovering a fill "
            "that happened while the Bridge was off does not.",
            failures.GATEWAY_HEADLINE,
            config.ibkr_tws_port,
        )
    try:
        ibkr.connect()
        # T1-98: der Zeitpunkt, ab dem diese Sitzung die Ereignisse von IBKR
        # mitbekommt. Alles, was VORHER abgesendet wurde, kann sie nicht
        # gesehen haben — und nur darauf darf der Abgleich ein Urteil faellen.
        session_connected_at = datetime.now(timezone.utc)
    except Exception as exc:
        # T1-101 A-3: die Portsuche laeuft ausschliesslich hier — im
        # Normalbetrieb wird kein zusaetzlicher Socket geoeffnet.
        answering = port_probe.scan(config.ibkr_tws_host)
        # T1-214 — antwortet ausschliesslich ein Gateway, ist „falscher Port"
        # die halbe Wahrheit. Der Kunde hat etwas Laufendes vor sich; was ihm
        # fehlt, ist die Berichtsfunktion, und die gibt es dort nicht.
        stoerung = (
            failures.gateway_statt_tws(config.ibkr_tws_port, answering)
            if port_probe.nur_gateway(answering)
            else failures.classify_connect_error(
                config.ibkr_tws_host,
                config.ibkr_tws_port,
                exc,
                answering,
                config.ibkr_client_id,
            )
        )
        return _abort(stoerung, log_file, argv)

    # T1-94-Sonde: nur lesen, nichts absenden, dann beenden. Steht hier und
    # nicht frueher, weil sie die Verbindung braucht — und hier, weil ab der
    # naechsten Zeile die Plattform ins Spiel kaeme, die sie nicht braucht.
    if probe_requested(sys.argv[1:]):
        try:
            run_probe(ibkr)
        finally:
            ibkr.disconnect()
        return 0

    api = OrdertuneApiClient(
        base_url=str(config.ordertune_api_base),
        token=config.ordertune_bridge_token,
        connection_id=config.ordertune_bridge_connection_id,
        fingerprint=fingerprint,
    )

    # T1-181 — ein wertloses Token ist fuer den Nutzer dasselbe wie gar keins.
    #
    # ## Der Befund
    #
    # Owner 2026-09-14: wer die Verbindung im Broker-Tab trennt und die
    # `bridge.env` neben der EXE liegen laesst, bekommt beim naechsten Start
    # einen Fehler — und keinen Assistenten.
    #
    # Der Grund stand oben: der Assistent geht auf, wenn `load_config()`
    # SCHEITERT. Hier laedt die Datei einwandfrei, sie ist nur nichts mehr
    # wert. Zwei verschiedene Ursachen, fuer den Nutzer derselbe Zustand — er
    # hat keine gueltigen Zugangsdaten und will weiterarbeiten.
    #
    # Ihn stattdessen mit einem gerahmten Block auf die Website zu schicken,
    # um dort eine Datei zu holen, ist genau der Umweg, den T1-178 abgeschafft
    # hat. Der kuerzere Weg steht schon im selben Fenster.
    #
    # ## Was nicht passiert
    #
    # Der Assistent geht nur auf, wenn `console.setup_wanted` erfuellt ist —
    # also nicht bei einem unbeaufsichtigten Start. Dort bleibt es beim
    # Abbruch, und das ist richtig: ein wartender Vorgang ohne jemanden davor
    # meldet keinen Herzschlag und ist von einem Absturz nicht zu
    # unterscheiden.
    api, handshake_fehler = _handshake_or_none(
        api, fingerprint, managed_accounts=ibkr.managed_accounts()
    )
    if handshake_fehler is not None:
        erneuerbar = failures.renewable_failure(
            handshake_fehler, str(config.ordertune_api_base)
        )
        neu_gekoppelt = False
        if erneuerbar is not None:
            alter_token = config.ordertune_bridge_token
            neu_gekoppelt = run_setup_cockpit(
                erneuerbar,
                env_path,
                argv,
                # Gewartet wird auf ANDERE Zugangsdaten, nicht auf eine
                # ladbare Datei — die laedt ja bereits.
                fertig=lambda: _token_changed(alter_token),
            )

        if not neu_gekoppelt:
            ibkr.disconnect()
            return _abort(
                failures.classify_handshake_error(
                    handshake_fehler, str(config.ordertune_api_base)
                ),
                log_file,
                argv,
            )

        config = load_config()
        api = OrdertuneApiClient(
            base_url=str(config.ordertune_api_base),
            token=config.ordertune_bridge_token,
            connection_id=config.ordertune_bridge_connection_id,
            fingerprint=fingerprint,
        )
        api, handshake_fehler = _handshake_or_none(
            api, fingerprint, managed_accounts=ibkr.managed_accounts()
        )
        if handshake_fehler is not None:
            # Einmal wird nachgefasst, nicht endlos. Scheitert auch die frische
            # Kopplung, liegt es an etwas, das der Assistent nicht loest.
            ibkr.disconnect()
            return _abort(
                failures.classify_handshake_error(
                    handshake_fehler, str(config.ordertune_api_base)
                ),
                log_file,
                argv,
            )

    dispatch_id_map: dict[int, str] = {}
    ibkr.subscribe_order_status_callback(_make_on_order_status(api, dispatch_id_map))

    # T1-88c: VOR der Schleife. Ohne diesen Schritt ist nach jedem Neustart
    # jeder vorher abgesendete Auftrag unauffindbar — und IBKR meldet TWS
    # taeglich gegen 05:00 MEZ zwangsweise ab.
    rebuild_dispatch_map(ibkr, dispatch_id_map)

    # T1-103 H: der Riegel gegen den zweiten Echtauftrag. Er muss vor dem
    # ersten Abruf stehen und ueberlebt als Datei den Neustart, gegen den er
    # schuetzt.
    submitted = SubmittedStore()
    # T1-471: die Notbremse, einmal beim Start aus bridge.env gelesen.
    grenzen = limits_aus_config(config)
    log.info(
        "Emergency brake (set on this machine only): at most %g %% of the "
        "account value per order%s, at most %d orders per UTC day.",
        grenzen.max_order_value_pct,
        (
            f" and {grenzen.max_order_value_usd:,.0f} USD"
            if grenzen.max_order_value_usd is not None
            else ""
        ),
        grenzen.max_orders_per_day,
    )
    # T1-207: wie weit das Archiv der TWS gelesen ist. Ueberlebt den
    # Neustart, weil der Neustart der Normalfall ist.
    trade_report_store = TradeReportStore()
    if not submitted.schreibbar:
        log.warning(
            "The bridge cannot remember which orders it already sent. Trading "
            "continues, but a restart between sending an order and confirming "
            "it to Ordertune could send that order twice."
        )

    # Der Handler setzt nur eine Fahne. Frueher rief er `sys.exit(0)` und raeumte
    # gleich selbst auf — mitten in einem Signal, also potenziell mitten in einem
    # laufenden Absendevorgang. Jetzt laeuft das Aufraeumen dort, wo es hingehoert:
    # im `finally` der Schleife, nachdem der aktuelle Durchgang zu Ende ist.
    def _shutdown(signum: int, frame: Any) -> None:
        log.info("Shutdown signal received (%d) — finishing current tick", signum)
        stop.set()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    log.info(
        "Loop started on the main thread (heartbeat %.0fs, pending %.0fs/%.0fs).",
        HEARTBEAT_INTERVAL_S,
        PENDING_INTERVAL_MARKET_S,
        PENDING_INTERVAL_OFF_S,
    )

    # T1-101 B-1 — das Cockpit. Beiwerk, und wird auch so behandelt: ein
    # Fehler beim Starten kostet die Anzeige, nie den Handel.
    # T1-223 — das Halte-Ereignis entsteht VOR dem Cockpit.
    #
    # Es gab es schon: `SIGINT`/`SIGTERM` setzen es, und aufgeraeumt wird im
    # `finally` der Schleife, nachdem der laufende Durchgang zu Ende ist. Der
    # Knopf im Cockpit erfindet deshalb nichts — er setzt dieselbe Fahne.
    #
    # Umgezogen ist nur die Zeile: bis zum 2026-09-23 entstand das Ereignis
    # erst NACH `start_cockpit`, und dann haette der Server nichts zu setzen
    # gehabt.
    stop = threading.Event()

    cockpit = start_cockpit(
        argv,
        config=config,
        version=__version__,
        fingerprint=fingerprint,
        log_file=log_file,
        session_connected_at=session_connected_at,
        write_access=ibkr.write_access(),
        gateway_instead_of_tws=auf_gateway,
        stop_event=stop,
    )
    # T1-207: den Befund aus dem Start noch einmal in den Zustandsblock, jetzt
    # wo es einen gibt. Ohne das stuende die erste Sitzung auf „unknown", und
    # der Kunde saehe die Warnung nur im Protokoll.
    _pruefe_export(config.tws_export_dir, cockpit, ibkr)

    # T1-177 D: wenn der Zugang entzogen wurde, haelt sich die Bridge selbst
    # an — und der Grund ueberlebt die Schleife, damit er danach im gerahmten
    # Block steht und nicht nur als Warnzeile im Protokoll.
    widerruf: failures.Failure | None = None

    try:
        def _beat() -> None:
            nonlocal widerruf
            # Zuerst das Lebenszeichen, dann die Fremdsicht. Umgekehrt haette
            # ein langsamer Abruf den Heartbeat verzoegert, und der ist das
            # Einzige, woran die Plattform erkennt, dass die Bridge lebt.
            # T1-249 (Nachtrag 2026-09-28): ZUERST messen, dann melden.
            #
            # Die Messung stand bis hierher mitten im Abgleich, hinter dessen
            # Abbruch „keine ungeklaerten Auftraege". Auf einem ruhigen Konto
            # wurde das Archiv damit nie gelesen und der Herzschlag trug das
            # Feld nie — zwoelf Takte am Stueck gemessen, auf einer Bridge, die
            # das Verzeichnis richtig eingestellt hatte.
            #
            # Faengt alles ab: eine unlesbare Platte darf das Lebenszeichen
            # nicht aufhalten. Ein Fehlschlag heisst hier nur, dass dieser Takt
            # ohne frische Messung meldet.
            try:
                archiv_fuellungen = miss_den_export(
                    ibkr,
                    export_dir=config.tws_export_dir,
                    report_store=trade_report_store,
                )
            except Exception as exc:  # pragma: no cover - defensiv
                log.warning("Could not read the TWS trade export: %s", exc)
                archiv_fuellungen = None

            snap, beat_error = _handle_heartbeat(api, ibkr)

            # Der Herzschlag ist der verlaessliche Melder: er laeuft jede
            # Minute und spricht immer mit der Plattform. Ein Widerruf faellt
            # hier also spaetestens nach einem Takt auf.
            if beat_error is not None and widerruf is None:
                widerruf = failures.revocation_failure(
                    beat_error, str(config.ordertune_api_base)
                )
                if widerruf is not None:
                    log.warning(
                        "Ordertune has revoked this bridge's access. Stopping "
                        "— a restart will not help until a new token is issued."
                    )
                    stop.set()
                    return
            _handle_external_executions(api, ibkr)
            # T1-416: der Export-Befund haengt an den Fuellungen des Tages und
            # wird deshalb mit jedem Takt neu gestellt, nicht nur beim Start.
            _pruefe_export(config.tws_export_dir, cockpit, ibkr)
            # T1-98: der Rueckweg. Laeuft NACH dem Lebenszeichen und nach der
            # Fremdsicht — er ist die langsamste der drei Aufgaben und die
            # einzige, deren Ausbleiben nichts kaputt macht.
            _handle_order_reconcile(
                api,
                ibkr,
                session_connected_at,
                export_dir=config.tws_export_dir,
                report_store=trade_report_store,
                aus_archiv=archiv_fuellungen,
            )
            # Ganz zuletzt, und nur lesend: der Zustandsblock. Er darf keinen
            # der drei Wege oben aufhalten.
            report_heartbeat(
                cockpit,
                ibkr.is_connected(),
                snap,
                beat_error,
                str(config.ordertune_api_base),
                write_access=ibkr.write_access(),
            )

        herzschlag = Herzschlag(_beat)

        def _poll() -> None:
            _handle_pending(
                api,
                ibkr,
                dispatch_id_map,
                submitted,
                grenzen,
                zwischendurch=herzschlag.wenn_faellig,
            )
            report_poll(cockpit)

        def _on_reconnected() -> None:
            """T1-152d — was eine neue Sitzung neu braucht."""
            nonlocal session_connected_at
            # T1-98: der Abgleich urteilt nur ueber Auftraege, die VOR dieser
            # Sitzung abgesendet wurden. Bliebe der alte Zeitpunkt stehen,
            # urteilte er ueber Auftraege der neuen mit.
            session_connected_at = datetime.now(timezone.utc)
            # T1-88c: die Zuordnung lebt im Arbeitsspeicher, und TWS vergibt
            # nach seinem Neustart neue Auftragsnummern. Ohne Wiederaufbau
            # faende ein Storno seinen Auftrag nicht — die Ursache des
            # Phantom-Stornos vom 2026-08-13.
            rebuild_dispatch_map(ibkr, dispatch_id_map)
            # T1-207: eine TWS, die zwischendurch neu gestartet wurde, kann den
            # Export verloren haben — die Einstellung haengt am Profil, nicht an
            # der Bridge. Also bei jeder neuen Sitzung erneut nachsehen.
            _pruefe_export(config.tws_export_dir, cockpit, ibkr)
            report_reconnect(cockpit, session_connected_at, ibkr.write_access())

        # T1-152d: der Rueckruf fuer Auftragszustaende wird hier bewusst NICHT
        # erneut angehaengt. Er haengt am `IB`-Objekt, nicht an der Verbindung,
        # und ueberlebt sie — ein zweites `+=` schickte jede Auftragsmeldung
        # doppelt.
        run_supervised(
            ibkr,
            heartbeat=herzschlag,
            pending=_poll,
            stop=stop,
            on_tick=lambda: handle_deferred_cancels(api),
            on_reconnected=_on_reconnected,
            on_disconnected=lambda: report_disconnect(cockpit),
        )
    finally:
        # T1-152d: das Ende wird sichtbar. Am 2026-09-04 stand nach dem
        # Verbindungsabbruch KEINE weitere Zeile im Protokoll — auch nicht
        # `Bridge exited normally.`, obwohl die nach diesem Block unbedingt
        # kommt. Welcher der drei Schritte nicht zurueckkam, war deshalb nicht
        # zu entscheiden. Beim naechsten Mal steht es da.
        log.info("Shutting down: stopping the cockpit.")
        stop_cockpit(cockpit, config.ibkr_client_id)
        log.info("Shutting down: disconnecting from IBKR.")
        ibkr.disconnect()
        log.info("Shutting down: closing the Ordertune client.")
        api.close()

    # T1-177 D: kein normales Ende. Der gerahmte Block sagt, was passiert ist
    # und was zu tun ist — dieselbe Ausgabe wie bei einem Startfehler, weil es
    # fuer den Nutzer dieselbe Sorte Nachricht ist. Er steht NACH dem
    # Aufraeumen, damit die TWS-Sitzung sauber geschlossen ist, bevor jemand
    # liest, dass er etwas tun soll.
    if widerruf is not None:
        return _abort(widerruf, log_file, argv)

    # T1-251: die Nummer des Vorgangs, an beiden Enden.
    #
    # Owner-Befund 2026-09-28: „Mir wird regelmaessig das Loeschen der Datei
    # verweigert, weil Prozesse im Hintergrund noch aktiv seien." Die Ursache
    # dafuer war der Absturzdialog — ein modales Fenster haelt den Vorgang am
    # Leben, und ein lebender Vorgang belegt seine EXE. Das ist behoben.
    #
    # Falls es trotzdem noch einmal vorkommt, soll es nicht wieder eine
    # Vermutung sein. Steht diese Zeile im Protokoll, hat der Vorgang sein Ende
    # erreicht, und was dann noch im Taskmanager steht, ist etwas anderes.
    # Fehlt sie, hat er es nicht — und die Zeile davor sagt, wo er haengt.
    log.info("Bridge exited normally (pid %s).", os.getpid())
    return 0


if __name__ == "__main__":
    sys.exit(main())
