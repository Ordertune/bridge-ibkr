"""T1-525 — der Herzschlag schlägt auch mitten in einem großen Stapel.

Befund Owner 2026-12-16: 385 Orders gingen in einem einzigen
`_handle_pending`-Aufruf hinaus. Von 12:39:23 bis 12:48:13 UTC kam kein
Herzschlag, die Plattform zeigte die Bridge als „Not reporting".
"""
from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace
from typing import Any

from ordertune_bridge_ibkr import main as m
from ordertune_bridge_ibkr.submitted_store import SubmittedStore


class _Uhr:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _FakeIbkr:
    def __init__(self, uhr: _Uhr | None = None) -> None:
        self.platziert: list[Any] = []
        self.uhr = uhr

    def get_live_equity(self) -> float:
        return 0.0

    def trading_account(self) -> str | None:
        return None

    def place_order(self, contract: Any, order: Any) -> Any:
        self.platziert.append(order)
        if self.uhr is not None:
            # Jede Order kostet 1,5 s, wie am 16.12. gemessen (rund 40/min).
            self.uhr.t += 1.5
        return SimpleNamespace(
            order=SimpleNamespace(orderId=4711 + len(self.platziert)),
            orderStatus=SimpleNamespace(status="PreSubmitted", filled=0),
            log=[],
        )


def _api(n: int):
    class Api:
        def get_pending(self):
            return SimpleNamespace(
                server_time="",
                pending=[
                    SimpleNamespace(
                        dispatch_id=f"disp-{i}",
                        order_intent={
                            "symbol": "NBIS",
                            "side": "buy",
                            "qty": 1,
                            "orderType": "day_limit",
                            "lmtPrice": 221.79,
                        },
                        expires_at=None,
                        cancel_requested=False,
                    )
                    for i in range(n)
                ],
                cancelling=[],
            )

        def ack_order(self, dispatch_id, *, broker_order_id, submitted_at):
            pass

        def result_order(self, dispatch_id, **kwargs):
            pass

    return Api()


def test_herzschlag_ueberspringt_innerhalb_des_intervalls() -> None:
    uhr = _Uhr()
    schlaege: list[float] = []
    h = m.Herzschlag(lambda: schlaege.append(uhr()), interval_s=60, monotonic=uhr)

    h.wenn_faellig()  # erster Schlag immer
    uhr.t += 30
    h.wenn_faellig()  # noch nicht fällig
    uhr.t += 30
    h.wenn_faellig()  # fällig
    assert schlaege == [1000.0, 1060.0]


def test_schleife_schlaegt_nicht_doppelt_nach_schlag_im_stapel() -> None:
    uhr = _Uhr()
    schlaege: list[float] = []
    h = m.Herzschlag(lambda: schlaege.append(uhr()), interval_s=60, monotonic=uhr)

    h.wenn_faellig()
    uhr.t += 5
    h()  # run_loop direkt danach: übersprungen
    assert len(schlaege) == 1
    uhr.t += 30
    h()  # run_loop nach halbem Intervall: schlägt
    assert len(schlaege) == 2


def test_grosser_stapel_schlaegt_zwischendurch(tmp_path) -> None:
    uhr = _Uhr()
    ibkr = _FakeIbkr(uhr)
    schlaege: list[float] = []
    h = m.Herzschlag(lambda: schlaege.append(uhr()), interval_s=60, monotonic=uhr)
    h()  # der Schlag vor dem Stapel, wie in run_loop

    m._handle_pending(
        _api(200), ibkr, {}, SubmittedStore(tmp_path), zwischendurch=h.wenn_faellig
    )

    # 200 = Standard-Tagesgrenze der Notbremse für Einstiege.
    assert len(ibkr.platziert) == 200
    # 200 × 1,5 s = 300 s → ohne Zwischenschlag 0, mit ihm alle 60 s einer.
    assert len(schlaege) - 1 >= 4
    luecken = [b - a for a, b in pairwise(schlaege)]
    assert max(luecken) <= 61.5


def test_kleiner_stapel_ruft_keinen_zusatzschlag(tmp_path) -> None:
    aufrufe: list[int] = []
    m._handle_pending(
        _api(1), _FakeIbkr(), {}, SubmittedStore(tmp_path),
        zwischendurch=lambda: aufrufe.append(1),
    )
    assert aufrufe == []


def test_fehler_im_zwischenschlag_haelt_den_stapel_nicht_an(tmp_path) -> None:
    ibkr = _FakeIbkr()

    def kaputt() -> None:
        raise RuntimeError("timeout")

    m._handle_pending(
        _api(3), ibkr, {}, SubmittedStore(tmp_path), zwischendurch=kaputt
    )
    assert len(ibkr.platziert) == 3
