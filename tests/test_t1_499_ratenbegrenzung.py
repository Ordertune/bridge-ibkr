"""T1-499 — Zustandsmeldungen gehen bei einer Ratenbegrenzung nicht verloren.

Befund 2026-12-09 (Bridge 0.38.1, Owner): nach dem Start meldete der erste
Abgleich jeden offenen Auftrag als `working` zurueck, riss die 120 Anfragen je
Minute der Plattform, versuchte jede Meldung dreimal in zwei Sekunden und gab
dann auf. Weil `should_report` den Zustand schon vor dem Senden gemerkt hatte,
kam dieselbe Meldung danach nie wieder durch.

Die Zusicherungen hier:
  1. Ein 429 wird nicht in Sekundenabstaenden wiederholt, sondern nach
     `Retry-After` behandelt (kurz: abwarten, lang: an den Aufrufer).
  2. Eine gescheiterte Meldung gilt nicht als gemeldet.
  3. Nach einem 429 bricht die Runde ab; der Rest kommt im naechsten Takt.
  4. Je Runde hoechstens MAX_ABGLEICH_MELDUNGEN_JE_RUNDE Meldungen.
  5. Was die Plattform schon als `working` fuehrt, wird nicht erneut gemeldet.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from ordertune_bridge_ibkr import api_client, main
from ordertune_bridge_ibkr.api_client import RateLimited, _request_with_retry
from ordertune_bridge_ibkr.order_reconcile import ReconcileAction

VERBUNDEN = datetime(2026, 12, 9, 11, 40, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _frische_merkliste():
    with main._REPORTED_LOCK:
        main._LAST_REPORTED.clear()
    yield
    with main._REPORTED_LOCK:
        main._LAST_REPORTED.clear()


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


# ── 1. der HTTP-Weg ─────────────────────────────────────────────────────────


def _client(antworten: list[httpx.Response]) -> tuple[httpx.Client, list[int]]:
    aufrufe: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        aufrufe.append(1)
        return antworten[min(len(aufrufe) - 1, len(antworten) - 1)]

    return httpx.Client(transport=httpx.MockTransport(handler)), aufrufe


def test_ein_langes_retry_after_geht_sofort_an_den_aufrufer(monkeypatch) -> None:
    geschlafen: list[float] = []
    monkeypatch.setattr(api_client.time, "sleep", geschlafen.append)
    client, aufrufe = _client(
        [httpx.Response(429, headers={"Retry-After": "60"}, json={"error": {}})]
    )

    with pytest.raises(RateLimited) as info:
        _request_with_retry("PUT", client, "https://x.test/api/bridge/v1/orders/a/result")

    assert len(aufrufe) == 1, "Drei Versuche in zwei Sekunden helfen gegen ein Minutenfenster nicht."
    assert geschlafen == []
    assert info.value.retry_after == 60
    assert info.value.response.status_code == 429
    assert isinstance(info.value, httpx.HTTPStatusError), "bestehende Aufrufer fangen HTTPStatusError"


def test_ein_kurzes_retry_after_wird_abgewartet(monkeypatch) -> None:
    geschlafen: list[float] = []
    monkeypatch.setattr(api_client.time, "sleep", geschlafen.append)
    client, aufrufe = _client(
        [
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )

    r = _request_with_retry("PUT", client, "https://x.test/a")

    assert r.status_code == 200
    assert len(aufrufe) == 2
    assert geschlafen == [2.0]


def test_ohne_retry_after_gilt_eine_minute(monkeypatch) -> None:
    monkeypatch.setattr(api_client.time, "sleep", lambda s: None)
    client, _ = _client([httpx.Response(429)])

    with pytest.raises(RateLimited) as info:
        _request_with_retry("PUT", client, "https://x.test/a")

    assert info.value.retry_after == api_client.RATE_LIMIT_DEFAULT_RETRY_AFTER_S


# ── 2.–5. der Abgleich ──────────────────────────────────────────────────────


class FakeIbkr:
    def open_trades(self) -> list[Any]:
        return []

    def completed_trades(self, api_only: bool = False) -> list[Any]:
        return []

    def fills(self) -> list[Any]:
        return []

    def trading_account(self) -> str:
        return "DU0000000"


class FakeApi:
    def __init__(self, rows: list[dict[str, Any]], *, limit_nach: int | None = None) -> None:
        self.rows = rows
        self.limit_nach = limit_nach
        self.versucht: list[str] = []
        self.gemeldet: list[str] = []

    def get_unresolved(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows]

    def result_order(self, dispatch_id: str, **kw: Any) -> None:
        self.versucht.append(dispatch_id)
        if self.limit_nach is not None and len(self.versucht) > self.limit_nach:
            r = httpx.Response(429, request=httpx.Request("PUT", "https://x.test"))
            raise RateLimited(r, 60.0)
        self.gemeldet.append(dispatch_id)


def _abgleich(monkeypatch, api: FakeApi, actions: list[ReconcileAction]) -> None:
    monkeypatch.setattr(main, "reconcile_open_dispatches", lambda **_: actions)
    main._handle_order_reconcile(api, FakeIbkr(), VERBUNDEN, aus_archiv=[])  # type: ignore[arg-type]


def _working(n: int) -> ReconcileAction:
    return ReconcileAction(dispatch_id=_id(n), status="working", reason_code=None, error_message=None)


def _cancelled(n: int) -> ReconcileAction:
    return ReconcileAction(
        dispatch_id=_id(n), status="cancelled", reason_code="cancelled_by_broker", error_message=None
    )


def test_nach_einem_429_kommt_der_rest_im_naechsten_takt(monkeypatch) -> None:
    """Der Fall vom 2026-12-09, nachgestellt: 25 Meldungen, ab der 10. ist das Fenster voll."""
    rows = [{"dispatchId": _id(n), "symbol": "X", "status": "submitting"} for n in range(25)]
    actions = [_cancelled(n) for n in range(25)]

    api = FakeApi(rows, limit_nach=9)
    _abgleich(monkeypatch, api, actions)

    assert len(api.gemeldet) == 9
    assert len(api.versucht) == 10, "nach dem ersten 429 bricht die Runde ab"

    # Naechster Takt, das Fenster ist wieder frei.
    api.limit_nach = None
    _abgleich(monkeypatch, api, actions)

    assert sorted(api.gemeldet) == sorted(_id(n) for n in range(25)), (
        "Jede Meldung kommt an. Bis 0.38.1 galten die gescheiterten als "
        "gemeldet und wurden nie nachgeholt."
    )
    assert len(api.gemeldet) == 25, "keine doppelt"


def test_eine_gescheiterte_meldung_gilt_nicht_als_gemeldet(monkeypatch) -> None:
    class Kaputt(FakeApi):
        def result_order(self, dispatch_id: str, **kw: Any) -> None:
            raise httpx.ConnectError("weg")

    rows = [{"dispatchId": _id(1), "symbol": "X", "status": "submitting"}]
    _abgleich(monkeypatch, Kaputt(rows), [_cancelled(1)])

    assert _id(1) not in main._LAST_REPORTED

    api = FakeApi(rows)
    _abgleich(monkeypatch, api, [_cancelled(1)])
    assert api.gemeldet == [_id(1)]


def test_die_zuruecknahme_stellt_den_stand_davor_her() -> None:
    assert main.should_report(_id(1), "working") is True
    assert main.should_report(_id(1), "cancelled") is True
    main._meldung_zuruecknehmen(_id(1), "cancelled", "working")
    assert main._LAST_REPORTED[_id(1)] == "working"


def test_die_zuruecknahme_laesst_eine_neuere_aussage_stehen() -> None:
    assert main.should_report(_id(1), "cancelled") is True
    # Parallel kam ein Ereignis mit der Fuellung durch.
    assert main.should_report(_id(1), "filled") is True
    main._meldung_zuruecknehmen(_id(1), "cancelled", None)
    assert main._LAST_REPORTED[_id(1)] == "filled"


def test_je_runde_hoechstens_die_grenze(monkeypatch) -> None:
    n_gesamt = main.MAX_ABGLEICH_MELDUNGEN_JE_RUNDE + 12
    rows = [{"dispatchId": _id(n), "symbol": "X", "status": "submitting"} for n in range(n_gesamt)]
    actions = [_cancelled(n) for n in range(n_gesamt)]
    api = FakeApi(rows)

    _abgleich(monkeypatch, api, actions)
    assert len(api.gemeldet) == main.MAX_ABGLEICH_MELDUNGEN_JE_RUNDE

    _abgleich(monkeypatch, api, actions)
    assert len(api.gemeldet) == n_gesamt
    assert len(set(api.gemeldet)) == n_gesamt


def test_was_die_plattform_schon_als_working_fuehrt_wird_nicht_gemeldet(monkeypatch) -> None:
    """Nach dem Neustart: 40 offene Auftraege, die Plattform kennt alle als `working`."""
    rows = [{"dispatchId": _id(n), "symbol": "X", "status": "working"} for n in range(40)]
    api = FakeApi(rows)

    _abgleich(monkeypatch, api, [_working(n) for n in range(40)])

    assert api.versucht == []
    # Gemerkt ist es trotzdem: ein spaeterer Wechsel ist eine Neuigkeit.
    assert main.should_report(_id(0), "working") is False
    assert main.should_report(_id(0), "filled") is True


def test_eine_alte_plattform_ohne_status_bekommt_die_meldung_wie_bisher(monkeypatch) -> None:
    rows = [{"dispatchId": _id(1), "symbol": "X"}]
    api = FakeApi(rows)

    _abgleich(monkeypatch, api, [_working(1)])

    assert api.gemeldet == [_id(1)]


def test_ein_anderer_zustand_als_auf_der_plattform_wird_gemeldet(monkeypatch) -> None:
    rows = [{"dispatchId": _id(1), "symbol": "X", "status": "submitting"}]
    api = FakeApi(rows)

    _abgleich(monkeypatch, api, [_working(1)])

    assert api.gemeldet == [_id(1)]
