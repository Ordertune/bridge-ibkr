"""T1-477 — `Inactive` nach Error 201 ist eine Ablehnung, kein lebender Auftrag.

Befund 2026-12-01 (Kunde, Echtgeldkonto, Bridge 0.37.0): IBKR lehnte ADSK,
VRTX, KDP und DXCM mit Error 201 ab („PLEASE LOGIN TO CLIENT PORTAL AND VERIFY
USING THE TOKEN WE <br>EMAILED TO YOU"). ib_insync setzte `Cancelled`, TWS
meldete unmittelbar danach `Inactive`. Die Bridge las `Inactive` als lebend,
loeschte die Nachpruefung und meldete `working`; der Abgleich danach
`unknown`. Das Order Management zeigte die Ablehnung nie.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ordertune_bridge_ibkr import main as m
from ordertune_bridge_ibkr.order_reconcile import (
    UnresolvedDispatch,
    reconcile_open_dispatches,
)
from ordertune_bridge_ibkr.order_vocabulary import (
    clear_cancel_reasons,
    rejection_reason_of,
)

TOKEN = (
    "Order abgewiesen - Grund:BEFORE WE CAN ACCEPT YOUR ORDER IN THIS SECURITY, "
    "PLEASE LOGIN TO CLIENT PORTAL AND VERIFY USING THE TOKEN WE <br>EMAILED TO "
    "YOU. AFTER YOU COMPLETE THE VERIFICATION PROCESS, PLEASE RESUBMIT YOUR "
    "ORDER<br>Allgemeine Pruefung innerhalb der STL-Trading-Gruppe wurde nicht "
    "bestanden."
)


@pytest.fixture(autouse=True)
def _reset():
    m._LAST_REPORTED.clear()
    m._PENDING_CANCEL_CHECKS.clear()
    clear_cancel_reasons()
    yield
    m._LAST_REPORTED.clear()
    m._PENDING_CANCEL_CHECKS.clear()
    clear_cancel_reasons()


class FakeApi:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def result_order(self, dispatch_id: str, **kwargs) -> None:
        self.calls.append({"dispatch_id": dispatch_id, **kwargs})


def _trade() -> SimpleNamespace:
    return SimpleNamespace(
        order=SimpleNamespace(orderId=56, orderType="LMT"),
        orderStatus=SimpleNamespace(status="Cancelled", filled=0.0, avgFillPrice=0.0),
        log=[
            SimpleNamespace(status="PendingSubmit", errorCode=0, message=""),
            SimpleNamespace(status="Cancelled", errorCode=201, message=TOKEN),
        ],
        fills=[],
    )


def test_inactive_nach_201_wird_als_ablehnung_gemeldet() -> None:
    api = FakeApi()
    on_status = m._make_on_order_status(api, {56: "disp-adsk"})
    trade = _trade()

    # Erst der Storno, den ib_insync aus Error 201 macht …
    on_status(trade)
    # … dann `Inactive` von TWS. ib_insync haengt einen Eintrag ohne Code an.
    trade.orderStatus.status = "Inactive"
    trade.log.append(SimpleNamespace(status="Inactive", errorCode=0, message=""))
    on_status(trade)
    m.handle_deferred_cancels(api, monotonic=lambda: 1e9)

    assert [c["status"] for c in api.calls] == ["rejected"]
    call = api.calls[0]
    assert call["reason_code"] == "rejected_by_broker"
    assert call["broker_confirmed_end"] is True
    assert "CLIENT PORTAL" in call["error_message"]
    assert "<br>" not in call["error_message"]


def test_inactive_ohne_ablehnung_bleibt_lebend() -> None:
    """Die Vorsicht aus T1-88b F4 bleibt: ohne 201 ist `Inactive` kein Ende."""
    api = FakeApi()
    on_status = m._make_on_order_status(api, {7: "disp-x"})
    trade = SimpleNamespace(
        order=SimpleNamespace(orderId=7, orderType="LMT"),
        orderStatus=SimpleNamespace(status="Inactive", filled=0.0, avgFillPrice=0.0),
        log=[SimpleNamespace(status="Inactive", errorCode=0, message="")],
        fills=[],
    )
    on_status(trade)
    assert [c["status"] for c in api.calls] == ["working"]


@dataclass
class FakeStatus:
    status: str


@dataclass
class FakeTrade:
    orderStatus: FakeStatus
    log: list = field(default_factory=list)
    advancedError: str = ""


VERBUNDEN = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
REF = "ot-123cb7b9-8474-4098-b46e-673c0b4a20d4"


def _dispatch() -> UnresolvedDispatch:
    return UnresolvedDispatch(
        dispatch_id=REF, symbol="ADSK", submitted_at=VERBUNDEN - timedelta(minutes=1)
    )


def _inactive_mit_201() -> FakeTrade:
    return FakeTrade(
        FakeStatus("Inactive"),
        log=[
            SimpleNamespace(errorCode=201, message=TOKEN),
            SimpleNamespace(errorCode=0, message=""),
        ],
    )


def test_abgleich_abgeschlossen_inactive_mit_201_ist_abgelehnt() -> None:
    actions = reconcile_open_dispatches(
        unresolved=[_dispatch()],
        open_by_ref={},
        completed_by_ref={REF: _inactive_mit_201()},
        session_connected_at=VERBUNDEN,
    )
    assert actions[0].status == "rejected"
    assert actions[0].reason_code == "rejected_by_broker"
    assert actions[0].broker_confirmed_end is True


def test_abgleich_offen_inactive_mit_201_ist_abgelehnt() -> None:
    actions = reconcile_open_dispatches(
        unresolved=[_dispatch()],
        open_by_ref={REF: _inactive_mit_201()},
        completed_by_ref={},
        session_connected_at=VERBUNDEN,
    )
    assert actions[0].status == "rejected"


def test_abgleich_inactive_ohne_protokoll_bleibt_ungeklaert() -> None:
    actions = reconcile_open_dispatches(
        unresolved=[_dispatch()],
        open_by_ref={},
        completed_by_ref={REF: FakeTrade(FakeStatus("Inactive"))},
        session_connected_at=VERBUNDEN,
    )
    assert actions[0].status == "unknown"


def test_br_faellt_aus_dem_wortlaut() -> None:
    grund = rejection_reason_of(_trade())
    assert grund is not None and "<br>" not in grund
    assert "TOKEN WE EMAILED" in grund
