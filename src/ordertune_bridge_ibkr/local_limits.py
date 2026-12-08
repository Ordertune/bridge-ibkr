"""T1-471 — Notbremse: Grenzen, die nur diese Maschine kennt.

## Wogegen

Alle fachlichen Grenzen (Anteil am Kontowert, Orders je Tag, Not-Aus) liegen
auf dem Server. Wird der Server uebernommen (Paket-Luecke, uebernommenes
GitHub- oder Railway-Konto), fallen sie mit ihm, und die Bridge fuehrte jede
Order aus, die `/orders/pending` liefert.

Diese Grenzen sind deshalb **kein fachlicher Filter**. Sie liegen weit ueber
jeder regulaeren Order (Positionsgroessen 0,25 bis 7 %) und sollen im
normalen Betrieb nie ausloesen. Der Grundsatz „Ordertune filtert nicht vor“
(2026-11-24) bleibt unberuehrt; J C hat die Notbremse am 2026-11-30
entschieden.

## Warum der Server sie nicht aendern kann

Die Werte kommen ausschliesslich aus `bridge.env` auf dieser Maschine
(`BridgeConfig`). Kein Feld aus Handshake, Pending-Antwort oder Order-Intent
wird als Grenze gelesen. Preise und Kontowert kommen, wo immer moeglich, aus
der eigenen TWS; ein Preis vom Server zaehlt nur, wenn er die Order TEURER
erscheinen laesst (Maximum), nie billiger.

## Was geprueft wird

1. **Orders je Tag** (UTC), gezaehlt aus dem Absende-Vermerk
   (`SubmittedStore`). Der Zaehler ueberlebt deshalb einen Neustart.
   T1-494: Gezaehlt wird je Absendung, eine Klammer (Einstieg mit Stop und
   Schlussauktion) zaehlt also einmal. Ein Ausstieg, der eine gehaltene
   Position nur verkleinert, zaehlt nicht und wird von der Tagesgrenze nie
   gestoppt. Am 2026-12-08 hat die Grenze nach einem Release all alle 32
   Ausstiege des Tages abgewiesen, weil die Einstiege vor ihnen kamen.
2. **Wert je Order** = Menge × hoechster bekannter Preis, gegen
   `MAX_ORDER_VALUE_PCT` des Kontowerts aus TWS und, falls gesetzt,
   `MAX_ORDER_VALUE_USD`.

Ausgenommen von 2 ist eine Order, die eine bestehende Position nur
**verkleinert** (Verkauf hoechstens der gehaltenen Long-Menge, Kauf hoechstens
der Short-Menge). Ein Ausstieg darf nie an der Notbremse haengen bleiben.

## Wenn etwas fehlt

- Kein Kontowert aus TWS: die Prozentgrenze kann nicht rechnen und entfaellt
  fuer diese Order (laut protokolliert). Die Grenze in USD und die Tagesgrenze
  gelten weiter.
- Kein Preis aus irgendeiner Quelle: die Wertgrenze kann nicht rechnen und
  entfaellt fuer diese Order (laut protokolliert), die Tagesgrenze gilt
  weiter. Owner-Entscheid 2026-12-03 (T1-479): vorher wurde die Order
  abgewiesen, und eine fehlende Kurszufuhr aus TWS vor Handelsbeginn hat so
  ganze Klammern blockiert.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

# Der Grund, der an der Zeile im Order Management steht. Er beginnt mit einem
# festen Wort, damit Plattform und Support ihn erkennen.
GRUND_PRAEFIX = "local_limit"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LocalLimits:
    max_order_value_pct: float
    max_order_value_usd: float | None
    max_orders_per_day: int


@dataclass(frozen=True)
class Urteil:
    erlaubt: bool
    grund: str | None = None
    # T1-494: ob die Absendung zur Tagesgrenze zaehlt. False fuer einen
    # Ausstieg aus gehaltener Position.
    zaehlt: bool = True


def tagesbeginn_utc(jetzt: datetime | None = None) -> float:
    jetzt = jetzt or datetime.now(timezone.utc)
    beginn = jetzt.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return beginn.timestamp()


def _zahl(roh: Any) -> float | None:
    try:
        wert = float(roh)
    except (TypeError, ValueError):
        return None
    if math.isnan(wert) or math.isinf(wert) or wert <= 0:
        return None
    return wert


def hoechster_preis(intent: dict[str, Any], tws_preis: float | None) -> float | None:
    """Der hoechste bekannte Preis: TWS, Limit, Referenz des Servers.

    Ein Preis vom Server kann die Order nur teurer machen, nie billiger. Ein
    Angreifer gewinnt also nichts, wenn er einen niedrigen Preis mitschickt.
    """
    kandidaten = [_zahl(tws_preis), _zahl(intent.get("lmtPrice"))]
    sizing = intent.get("bridgeSizingConfig")
    if isinstance(sizing, dict):
        kandidaten.append(_zahl(sizing.get("entryPriceReference")))
    bekannt = [p for p in kandidaten if p is not None]
    return max(bekannt) if bekannt else None


def zaehlt_zur_tagesgrenze(
    intent: dict[str, Any], kinder: list[dict[str, Any]], gehalten: float | None
) -> bool:
    """T1-494 — ob diese Absendung die Tagesgrenze belastet.

    Eine Klammer zaehlt einmal (ueber ihren Elternteil), ein Ausstieg, der
    nur eine gehaltene Position verkleinert, gar nicht.
    """
    if kinder:
        return True
    menge = _zahl(intent.get("qty")) or 0.0
    return not verkleinert_nur(str(intent.get("side") or ""), menge, gehalten)


def verkleinert_nur(side: str, qty: float, gehalten: float | None) -> bool:
    """True, wenn die Order eine bestehende Position nur verkleinert."""
    if gehalten is None or qty <= 0:
        return False
    seite = side.strip().upper()
    if seite == "SELL":
        return gehalten > 0 and qty <= gehalten
    if seite == "BUY":
        return gehalten < 0 and qty <= -gehalten
    return False


def pruefe_tagesgrenze(limits: LocalLimits, heute_abgeschickt: int, neu: int) -> Urteil:
    if heute_abgeschickt + neu > limits.max_orders_per_day:
        return Urteil(
            False,
            f"{GRUND_PRAEFIX}: {heute_abgeschickt} orders already sent today (UTC); "
            f"the limit set on this machine is {limits.max_orders_per_day} "
            "(MAX_ORDERS_PER_DAY in bridge.env).",
        )
    return Urteil(True)


def pruefe_orderwert(
    limits: LocalLimits,
    *,
    intent: dict[str, Any],
    kontowert_usd: float,
    tws_preis: float | None,
    gehalten: float | None,
) -> Urteil:
    side = str(intent.get("side") or "")
    qty = _zahl(intent.get("qty")) or 0.0
    symbol = str(intent.get("symbol") or "?")

    if verkleinert_nur(side, qty, gehalten):
        return Urteil(True)

    preis = hoechster_preis(intent, tws_preis)
    if preis is None:
        # T1-479: nur warnen. Die Tagesgrenze ist bereits geprueft.
        log.warning(
            "Emergency brake: no price for %s from TWS or the order, so the "
            "order value cannot be checked against the limit set on this "
            "machine. The order is sent; the daily limit still applies.",
            symbol,
        )
        return Urteil(True)
    wert = qty * preis

    if limits.max_order_value_usd is not None and wert > limits.max_order_value_usd:
        return Urteil(
            False,
            f"{GRUND_PRAEFIX}: order value about {wert:,.0f} USD ({symbol} "
            f"{qty:g} x {preis:,.2f}) is above the limit set on this machine "
            f"of {limits.max_order_value_usd:,.0f} USD (MAX_ORDER_VALUE_USD in "
            "bridge.env).",
        )

    if kontowert_usd > 0:
        grenze = kontowert_usd * limits.max_order_value_pct / 100.0
        if wert > grenze:
            return Urteil(
                False,
                f"{GRUND_PRAEFIX}: order value about {wert:,.0f} USD ({symbol} "
                f"{qty:g} x {preis:,.2f}) is {wert / kontowert_usd * 100:.0f} % "
                f"of the account value; the limit set on this machine is "
                f"{limits.max_order_value_pct:g} % (MAX_ORDER_VALUE_PCT in "
                "bridge.env).",
            )
    return Urteil(True)
