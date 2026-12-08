"""T1-471 — die Notbremse mit Grenzen, die nur diese Maschine kennt.

AK1: Eine Order ueber der lokalen Grenze geht nicht hinaus und wird als
     `rejected` mit Grund gemeldet.
AK2: Der Server kann die Grenzen nicht aendern: kein Feld aus Order-Intent
     oder Pending-Antwort wird als Grenze gelesen, und ein niedriger Preis vom
     Server macht eine Order nicht billiger.
"""
from __future__ import annotations

import inspect
import stat
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ordertune_bridge_ibkr import local_limits as ll
from ordertune_bridge_ibkr import main as m
from ordertune_bridge_ibkr.submitted_store import SubmittedStore

GRENZEN = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=100)


class _Ibkr:
    def __init__(self, *, equity: float = 100_000.0, preis: float | None = 100.0, gehalten: float | None = 0.0) -> None:
        self.platziert: list[Any] = []
        self._equity = equity
        self._preis = preis
        self._gehalten = gehalten

    def get_live_equity(self) -> float:
        return self._equity

    def trading_account(self) -> str | None:
        return None

    def reference_price(self, symbol: str) -> float | None:
        return self._preis

    def held_quantity(self, symbol: str) -> float | None:
        return self._gehalten

    def place_order(self, contract: Any, order: Any) -> Any:
        self.platziert.append(order)
        return SimpleNamespace(
            order=SimpleNamespace(orderId=900 + len(self.platziert)),
            orderStatus=SimpleNamespace(status="PreSubmitted", filled=0),
            log=[],
        )


def _api(intent: dict[str, Any]):
    results: list[dict[str, Any]] = []

    class Api:
        def get_pending(self):
            return SimpleNamespace(
                server_time="",
                pending=[
                    SimpleNamespace(
                        dispatch_id="disp-1",
                        order_intent=intent,
                        expires_at=None,
                        cancel_requested=False,
                    )
                ],
                cancelling=[],
            )

        def ack_order(self, dispatch_id, *, broker_order_id, submitted_at):
            pass

        def result_order(self, dispatch_id, **kwargs):
            results.append({"dispatchId": dispatch_id, **kwargs})

    return Api(), results


def _kauf(qty: float, **extra: Any) -> dict[str, Any]:
    return {"symbol": "NBIS", "side": "buy", "qty": qty, "orderType": "market", **extra}


# ── AK1: ueber der Grenze geht nichts hinaus ────────────────────────────────


def test_regulaere_order_geht_durch(tmp_path) -> None:
    api, results = _api(_kauf(50))  # 5.000 USD = 5 %
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), GRENZEN)
    assert len(ibkr.platziert) == 1
    assert results == []


def test_order_ueber_der_prozentgrenze_wird_abgewiesen(tmp_path) -> None:
    api, results = _api(_kauf(400))  # 40.000 USD = 40 %
    ibkr = _Ibkr()
    store = SubmittedStore(tmp_path)
    m._handle_pending(api, ibkr, {}, store, GRENZEN)
    assert ibkr.platziert == []
    assert len(results) == 1
    assert results[0]["status"] == "rejected"
    assert results[0]["error_message"].startswith("local_limit:")
    assert "MAX_ORDER_VALUE_PCT" in results[0]["error_message"]
    assert not store.bereits_abgeschickt("disp-1")


def test_feste_grenze_in_usd_gilt_auch_ohne_kontowert(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=10_000.0, max_orders_per_day=100)
    api, results = _api(_kauf(200))  # 20.000 USD
    ibkr = _Ibkr(equity=0.0)
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), grenzen)
    assert ibkr.platziert == []
    assert "MAX_ORDER_VALUE_USD" in results[0]["error_message"]


def test_tagesgrenze_zaehlt_aus_der_datei_und_ueberlebt_den_neustart(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=3)
    store = SubmittedStore(tmp_path)
    for i in range(3):
        store.vermerken(f"frueher-{i}", zaehlt=True)
    neu_gestartet = SubmittedStore(tmp_path)
    api, results = _api(_kauf(1))
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, neu_gestartet, grenzen)
    assert ibkr.platziert == []
    assert "MAX_ORDERS_PER_DAY" in results[0]["error_message"]


def test_ohne_preis_wird_nur_gewarnt(tmp_path, caplog) -> None:
    """T1-479 (Owner-Entscheid 2026-12-03): ohne Preis warnen, nicht sperren."""
    api, results = _api(_kauf(1))
    ibkr = _Ibkr(preis=None)
    with caplog.at_level("WARNING"):
        m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), GRENZEN)
    assert len(ibkr.platziert) == 1
    assert results == []
    assert "no price for NBIS" in caplog.text


def test_ohne_preis_gilt_die_tagesgrenze_weiter(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=1)
    store = SubmittedStore(tmp_path)
    store.vermerken("frueher-0", zaehlt=True)
    api, results = _api(_kauf(1))
    ibkr = _Ibkr(preis=None)
    m._handle_pending(api, ibkr, {}, store, grenzen)
    assert ibkr.platziert == []
    assert "MAX_ORDERS_PER_DAY" in results[0]["error_message"]


def test_ausstieg_aus_gehaltener_position_ist_nie_gesperrt(tmp_path) -> None:
    intent = {"symbol": "NBIS", "side": "sell", "qty": 900, "orderType": "market"}
    api, results = _api(intent)  # 90.000 USD, aber nur Verkleinerung
    ibkr = _Ibkr(gehalten=900.0)
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), GRENZEN)
    assert len(ibkr.platziert) == 1
    assert results == []


def test_verkauf_ueber_den_bestand_hinaus_wird_geprueft(tmp_path) -> None:
    intent = {"symbol": "NBIS", "side": "sell", "qty": 900, "orderType": "market"}
    api, results = _api(intent)
    ibkr = _Ibkr(gehalten=100.0)
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), GRENZEN)
    assert ibkr.platziert == []
    assert results[0]["status"] == "rejected"


def test_abgewiesene_klammer_meldet_auch_die_kinder(tmp_path) -> None:
    intent = _kauf(
        400,
        attachedExits=[{"dispatchId": "kind-1", "side": "sell", "qty": 400, "orderType": "moc"}],
    )
    api, results = _api(intent)
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), GRENZEN)
    assert ibkr.platziert == []
    assert {r["dispatchId"] for r in results} == {"disp-1", "kind-1"}


def test_moc_kind_ohne_eigenen_preis_erbt_den_preis_des_einstiegs(tmp_path) -> None:
    """T1-479 — Anlassfall 2026-12-03 (Day Ripper WMT, vor Handelsbeginn).

    TWS lieferte noch keinen Kurs. Der Einstieg trug Limit und Referenzpreis,
    das MOC-Kind trug keinen Preis und liess die ganze Klammer an „no price"
    scheitern, bei jedem Versuch.
    """
    intent = {
        "symbol": "WMT",
        "side": "buy",
        "qty": 11,
        "orderType": "day_limit",
        "lmtPrice": 122.89,
        "bridgeSizingConfig": {"equityMode": "full_equity", "positionSizePct": 4, "baseEquityAmount": None, "entryPriceReference": 122.89},
        "attachedExits": [
            {"dispatchId": "kind-stop", "signalId": "1", "side": "sell", "qty": 11,
             "orderType": "stop", "lmtPrice": 110.6, "ocaGroup": "OCA_X", "ocaType": 3},
            {"dispatchId": "kind-moc", "signalId": "2", "side": "sell", "qty": 11,
             "orderType": "moc", "lmtPrice": None, "ocaGroup": "OCA_X", "ocaType": 3},
        ],
    }
    api, results = _api(intent)
    # Kontowert so, dass 4 % genau 11 Stueck ergeben (wie am 03.12. beim Kunden).
    ibkr = _Ibkr(equity=33_800.0, preis=None)
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path), GRENZEN)
    assert not any(
        "no price" in (r.get("error_message") or "") for r in results
    ), results
    assert len(ibkr.platziert) >= 1


def test_kind_mit_geerbtem_preis_wird_gegen_die_grenze_geprueft() -> None:
    """Der geerbte Preis zaehlt: ein zu grosses Kind faellt weiter durch."""
    kind = {"symbol": "WMT", "side": "sell", "qty": 400, "orderType": "moc"}
    urteil = ll.pruefe_orderwert(
        GRENZEN, intent=kind, kontowert_usd=100_000.0, tws_preis=100.0, gehalten=None
    )
    assert not urteil.erlaubt
    assert "MAX_ORDER_VALUE_PCT" in (urteil.grund or "")


# ── AK2: der Server kann die Grenzen nicht verschieben ──────────────────────


def test_niedriger_preis_vom_server_macht_die_order_nicht_billiger() -> None:
    intent = _kauf(400, lmtPrice=1.0, bridgeSizingConfig={"entryPriceReference": 1.0})
    urteil = ll.pruefe_orderwert(GRENZEN, intent=intent, kontowert_usd=100_000.0, tws_preis=100.0, gehalten=0.0)
    assert not urteil.erlaubt


def test_grenzfelder_im_intent_werden_ignoriert() -> None:
    intent = _kauf(
        400,
        maxOrderValuePct=1000,
        max_order_value_pct=1000,
        maxOrdersPerDay=10_000,
        localLimits={"max_order_value_pct": 1000},
    )
    urteil = ll.pruefe_orderwert(GRENZEN, intent=intent, kontowert_usd=100_000.0, tws_preis=100.0, gehalten=0.0)
    assert not urteil.erlaubt


def test_grenzen_kommen_nur_aus_der_lokalen_konfiguration() -> None:
    quelle = inspect.getsource(ll)
    assert "api_client" not in quelle
    assert "requests" not in quelle
    signatur = inspect.signature(m.limits_aus_config)
    assert list(signatur.parameters) == ["config"]


# ── T1-494: Klammer zaehlt einmal, Ausstiege zaehlen nicht ─────────────────
#
# 2026-12-08, Konto …4333: Release all mit 76 Einstiegen (19 Klammern) und
# 32 Ausstiegsorders. Jedes Klammer-Bein zaehlte einzeln, nach 100 Vermerken
# stoppte die Notbremse alle Ausstiege des Tages.


def _klammer(qty: float = 10) -> dict[str, Any]:
    kind = {
        "executionId": "e-kind",
        "signalId": "1",
        "side": "sell",
        "qty": qty,
        "lmtPrice": None,
    }
    return _kauf(
        qty,
        orderType="day_limit",
        lmtPrice=100.0,
        attachedExits=[
            {**kind, "dispatchId": "kind-stop", "orderType": "stop", "lmtPrice": 90.0},
            {**kind, "dispatchId": "kind-moc", "orderType": "moc"},
        ],
    )


def _voll(store: SubmittedStore, anzahl: int) -> None:
    for i in range(anzahl):
        store.vermerken(f"frueher-{i}", zaehlt=True)


def test_klammer_zaehlt_einmal(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=2)
    store = SubmittedStore(tmp_path)
    _voll(store, 1)
    api, results = _api(_klammer())
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, store, grenzen)
    assert len(ibkr.platziert) == 3, results
    assert results == []
    beginn = ll.tagesbeginn_utc()
    assert store.gezaehlt_seit(beginn) == 2
    assert store.anzahl_seit(beginn) == 4


def test_ausstieg_aus_gehaltener_position_geht_bei_voller_tagesgrenze_hinaus(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=1)
    store = SubmittedStore(tmp_path)
    _voll(store, 1)
    intent = {"symbol": "NBIS", "side": "sell", "qty": 3, "orderType": "moc"}
    api, results = _api(intent)
    ibkr = _Ibkr(gehalten=3.0)
    m._handle_pending(api, ibkr, {}, store, grenzen)
    assert len(ibkr.platziert) == 1
    assert results == []
    # Und er zaehlt nicht: der Zaehler steht weiter bei eins.
    assert store.gezaehlt_seit(ll.tagesbeginn_utc()) == 1


def test_verkauf_ueber_den_bestand_bleibt_an_der_tagesgrenze(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=1)
    store = SubmittedStore(tmp_path)
    _voll(store, 1)
    intent = {"symbol": "NBIS", "side": "sell", "qty": 5, "orderType": "moc"}
    api, results = _api(intent)
    ibkr = _Ibkr(gehalten=3.0)
    m._handle_pending(api, ibkr, {}, store, grenzen)
    assert ibkr.platziert == []
    assert "MAX_ORDERS_PER_DAY" in results[0]["error_message"]


def test_unbekannter_bestand_zaehlt_als_neue_order(tmp_path) -> None:
    grenzen = ll.LocalLimits(max_order_value_pct=30.0, max_order_value_usd=None, max_orders_per_day=1)
    store = SubmittedStore(tmp_path)
    _voll(store, 1)
    intent = {"symbol": "NBIS", "side": "sell", "qty": 1, "orderType": "moc"}
    api, results = _api(intent)
    ibkr = _Ibkr(gehalten=None)
    m._handle_pending(api, ibkr, {}, store, grenzen)
    assert ibkr.platziert == []
    assert "MAX_ORDERS_PER_DAY" in results[0]["error_message"]


def test_zaehler_ueberlebt_den_neustart_und_vergessen_nimmt_zurueck(tmp_path) -> None:
    store = SubmittedStore(tmp_path)
    store.vermerken("a", zaehlt=True)
    store.vermerken("b")
    store.vermerken("c", zaehlt=True)
    store.vergessen("c")
    neu = SubmittedStore(tmp_path)
    assert neu.gezaehlt_seit(ll.tagesbeginn_utc()) == 1
    assert neu.anzahl_seit(ll.tagesbeginn_utc()) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Windows kennt den Modus nicht")
def test_zaehldatei_ist_nur_fuer_den_besitzer_lesbar(tmp_path) -> None:
    store = SubmittedStore(tmp_path)
    store.vermerken("a", zaehlt=True)
    zaehl = tmp_path / "brake-day-count.json"
    assert stat.S_IMODE(zaehl.stat().st_mode) == 0o600


def test_standardgrenze_ist_200() -> None:
    from ordertune_bridge_ibkr.config import BridgeConfig

    assert BridgeConfig.model_fields["max_orders_per_day"].default == 200
    assert m.STANDARD_GRENZEN.max_orders_per_day == 200
