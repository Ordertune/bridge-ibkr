"""T1-56: Position-Sizing Recompute-Check.

Server sendet pre-computed qty + sizing_config. Bridge recomputet mit
frischer Live-Equity aus IBKR und rejected wenn Drift > 5%.

T1-481: Wofuer die Pruefung da ist — keine Order senden, deren Groesse auf
einem veralteten oder falschen Depotwert des Servers beruht. Gegen
Rundungsunterschiede von einem Stueck schuetzt sie nichts. Schickt der Server
seinen ungerundeten Wert (`serverRawQty`), vergleicht die Bridge deshalb
Dezimalwert mit Dezimalwert; die gerundete Menge des Servers geht danach
unveraendert hinaus. Ohne das Feld gilt die alte Regel (gerundet gegen
gerundet), damit ein aelterer Server nicht ungeprueft durchkommt.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

#: Hoechste erlaubte relative Abweichung, fuer beide Regeln dieselbe.
DRIFT_THRESHOLD = 0.05


@dataclass
class SizingConfig:
    equity_mode: Literal["fixed_base", "full_equity"]
    position_size_pct: float
    base_equity_amount: float | None


def recompute_raw_qty(config: SizingConfig, entry_price: float, live_equity: float) -> float:
    """Die Menge vor dem Runden — T1-481, Gegenstueck zu `rawQty` im Server."""
    if entry_price <= 0:
        return 0.0
    if config.equity_mode == "fixed_base":
        equity = config.base_equity_amount or 0.0
    else:
        equity = live_equity

    notional = equity * (config.position_size_pct / 100.0)
    if notional <= 0:
        return 0.0
    return notional / entry_price


def recompute_qty(config: SizingConfig, entry_price: float, live_equity: float) -> int:
    """Berechne die Qty aus Sizing-Config + Entry-Price + Live-Equity."""
    return round(recompute_raw_qty(config, entry_price, live_equity))


def sizing_drift_exceeds_threshold(
    server_qty: int, recomputed_qty: int, threshold: float = DRIFT_THRESHOLD
) -> bool:
    """True wenn die Drift zwischen Server-Qty und Bridge-Recompute > threshold."""
    if server_qty == 0:
        return recomputed_qty != 0
    return abs(recomputed_qty - server_qty) / abs(server_qty) > threshold


def _positive_zahl(wert: Any) -> float | None:
    """Eine endliche Zahl groesser 0, sonst None (bool zaehlt nicht als Zahl)."""
    if isinstance(wert, bool) or not isinstance(wert, (int, float)):
        return None
    zahl = float(wert)
    if not math.isfinite(zahl) or zahl <= 0:
        return None
    return zahl


def sizing_drift_message(
    server_qty: int, sizing_conf: dict[str, Any], live_equity: float
) -> str | None:
    """Ablehnungstext, wenn die Menge nicht zum Live-Depotwert passt, sonst None.

    T1-481: mit `serverRawQty` Dezimalwert gegen Dezimalwert, ohne das Feld (oder
    mit unbrauchbarem Wert) die alte Regel aus T1-56.
    """
    cfg = SizingConfig(
        equity_mode=sizing_conf["equityMode"],
        position_size_pct=float(sizing_conf["positionSizePct"]),
        base_equity_amount=(
            float(sizing_conf["baseEquityAmount"])
            if sizing_conf.get("baseEquityAmount") is not None
            else None
        ),
    )
    entry_ref = float(sizing_conf["entryPriceReference"])

    server_raw = _positive_zahl(sizing_conf.get("serverRawQty"))
    if server_raw is not None:
        bridge_raw = recompute_raw_qty(cfg, entry_ref, live_equity)
        if abs(bridge_raw - server_raw) / server_raw <= DRIFT_THRESHOLD:
            return None
        return (
            f"Server-Menge {server_qty} ({server_raw:.2f}), hier neu berechnet "
            f"{bridge_raw:.2f} bei Depotwert {live_equity:.2f}."
        )

    recomputed = recompute_qty(cfg, entry_ref, live_equity)
    if not sizing_drift_exceeds_threshold(server_qty, recomputed):
        return None
    return (
        f"Server-Menge {server_qty}, hier neu berechnet "
        f"{recomputed} bei Depotwert {live_equity:.2f}."
    )
