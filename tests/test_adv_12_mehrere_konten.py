"""ADV-12 — ein Bridge-Login handelt mehrere Konten.

advisory.orderdynamics.io ordnet die Konten eines IBKR-Logins einzeln
Endkunden zu und antwortet auf den Herzschlag mit `tradingAccountIds`. Diese
Zusicherungen halten fest:

- je freigegebenem Konto geht ein eigener Schnappschuss hinaus (AC-8),
- jeder Auftrag liest Kapital und Bestand nur seines Zielkontos und traegt
  genau dieses Konto, auch an den Kindern (AC-6),
- ein Zielkonto, das die Plattform nicht freigegeben hat, wird abgewiesen;
  eines, das TWS gerade nicht nennt, bleibt liegen (AC-7),
- ohne `tradingAccountIds` bleibt alles wie bisher (AC-11, interactive).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from ordertune_bridge_ibkr import main as m
from ordertune_bridge_ibkr.api_client import OrdertuneApiClient
from ordertune_bridge_ibkr.ibkr_client import IbkrClient
from ordertune_bridge_ibkr.submitted_store import SubmittedStore
from ordertune_bridge_ibkr.trading_account import (
    ZIEL_ABWEISEN,
    ZIEL_WARTEN,
    antwort_aus_json,
    pruefe_zielkonto_mehrere,
)

SARAH = "U1111111"
MUELLER = "U2222222"
FREI = "U3333333"
LOGIN = [SARAH, MUELLER, FREI]


# ── Heartbeat-Antwort ────────────────────────────────────────────────────────


def test_antwort_ohne_liste_ist_der_alte_betrieb() -> None:
    antwort = antwort_aus_json({"tradingAccountId": SARAH})
    assert antwort.konten is None
    assert antwort.konto == SARAH


def test_antwort_mit_liste() -> None:
    antwort = antwort_aus_json(
        {"tradingAccountId": None, "tradingAccountIds": [MUELLER, " ", SARAH, SARAH, 7]}
    )
    assert antwort.konto_gemeldet is True
    assert antwort.konten == (SARAH, MUELLER), "sortiert, ohne Leeres, Doppeltes, Fremdes"


def test_leere_liste_ist_eine_aussage() -> None:
    assert antwort_aus_json({"tradingAccountId": None, "tradingAccountIds": []}).konten == ()


def test_keine_liste_ist_keine_aussage() -> None:
    assert antwort_aus_json({"tradingAccountIds": "U1111111"}).konten is None
    assert antwort_aus_json(None).konten is None


# ── Zielkonto bei mehreren Konten ────────────────────────────────────────────


def test_zielkonto_mehrere() -> None:
    frei = (SARAH, MUELLER)
    assert pruefe_zielkonto_mehrere(SARAH, frei, LOGIN)[0] is None
    assert pruefe_zielkonto_mehrere(None, frei, LOGIN)[0] == ZIEL_ABWEISEN
    assert pruefe_zielkonto_mehrere(FREI, frei, LOGIN)[0] == ZIEL_ABWEISEN
    assert pruefe_zielkonto_mehrere(SARAH, (), LOGIN)[0] == ZIEL_ABWEISEN
    assert pruefe_zielkonto_mehrere(SARAH, frei, [MUELLER])[0] == ZIEL_WARTEN
    assert pruefe_zielkonto_mehrere(SARAH, frei, None)[0] == ZIEL_WARTEN


def test_ablehnungstext_maskiert() -> None:
    for ziel in (FREI, SARAH):
        _, text = pruefe_zielkonto_mehrere(ziel, (MUELLER,), [MUELLER])
        assert ziel not in text


# ── IbkrClient im Fokus eines Kontos ─────────────────────────────────────────


@dataclass
class _Wert:
    account: str
    tag: str
    value: str
    currency: str


def _pos(konto: str, symbol: str, menge: float) -> Any:
    return SimpleNamespace(
        account=konto,
        contract=SimpleNamespace(symbol=symbol, conId=1, currency="USD"),
        position=menge,
        avgCost=100.0,
    )


class _FakeIB:
    def __init__(self) -> None:
        self.werte = [
            _Wert(SARAH, "NetLiquidation", "250000", "USD"),
            _Wert(SARAH, "TotalCashValue", "50000", "USD"),
            _Wert(MUELLER, "NetLiquidation", "1000000", "USD"),
            _Wert(MUELLER, "TotalCashValue", "1000000", "USD"),
        ]
        self.abos: list[str] = []

    def managedAccounts(self) -> list[str]:
        return list(LOGIN)

    def accountValues(self) -> list[_Wert]:
        return list(self.werte)

    def positions(self, account: str = "") -> list[Any]:
        alle = [_pos(SARAH, "BBY", 8), _pos(MUELLER, "BBY", 100)]
        return [p for p in alle if not account or p.account == account]

    def portfolio(self, account: str = "") -> list[Any]:
        return []

    async def reqAccountUpdatesAsync(self, account: str) -> None:
        self.abos.append(account)

    def run(self, aw: Any, timeout: float | None = None) -> Any:
        try:
            aw.send(None)
        except StopIteration as stop:
            return stop.value
        return None

    def isConnected(self) -> bool:
        return True


def _client(fake: _FakeIB) -> IbkrClient:
    c = IbkrClient.__new__(IbkrClient)
    c._ib = fake  # type: ignore[assignment]
    c._vorgabe_konto = None
    c._vorgabe_gewarnt = None
    c._positions_known = True
    c._multi_account_warned = False
    c._portfolio_abo_konto = None
    c._account_resubscribed_at = None
    return c


def test_fokus_gilt_nur_fuer_freigegebene_konten() -> None:
    c = _client(_FakeIB())
    c.set_trading_accounts((SARAH, MUELLER))
    with c.fuer_konto(SARAH):
        assert c.trading_account() == SARAH
    with c.fuer_konto(FREI):
        assert c.trading_account() is None, "nicht freigegeben: kein Konto"
    assert c.trading_account() is None, "ohne Fokus bei mehreren Konten wird nicht geraten"


def test_fokus_ohne_liste_gibt_nie_ein_konto() -> None:
    c = _client(_FakeIB())
    with c.fuer_konto(SARAH):
        assert c.trading_account() is None


def test_im_fokus_nur_werte_und_bestand_dieses_kontos() -> None:
    c = _client(_FakeIB())
    c.set_trading_accounts((SARAH, MUELLER))
    with c.fuer_konto(MUELLER):
        assert c.get_live_equity() == 1_000_000.0
        assert c.held_quantity("BBY") == 100
    with c.fuer_konto(SARAH):
        assert c.get_live_equity() == 250_000.0
        assert c.held_quantity("BBY") == 8


def test_im_fokus_eines_gesperrten_kontos_wird_nichts_ueber_alle_gelesen() -> None:
    c = _client(_FakeIB())
    c.set_trading_accounts((SARAH,))
    with c.fuer_konto(MUELLER):
        assert c.get_live_equity() == 0.0, "kein Depotwert aus fremden Konten"
        assert c.held_quantity("BBY") is None, "kein Bestand ueber alle Konten"


def test_portfolio_wird_beim_kontowechsel_neu_abonniert() -> None:
    fake = _FakeIB()
    c = _client(fake)
    c.set_trading_accounts((SARAH, MUELLER))
    for konto in (SARAH, SARAH, MUELLER, SARAH):
        with c.fuer_konto(konto):
            c._positions()
    assert fake.abos == [SARAH, MUELLER, SARAH]


# ── Herzschlag ───────────────────────────────────────────────────────────────


class _SnapIbkr:
    """Liefert je Fokus einen Schnappschuss; ein Konto scheitert beim Lesen."""

    def __init__(self, konten: tuple[str, ...] | None, kaputt: str | None = None) -> None:
        self.konten = konten
        self.kaputt = kaputt
        self.fokus: str | None = None

    def mehrkonten(self) -> tuple[str, ...] | None:
        return self.konten

    def managed_accounts(self) -> list[str]:
        return [SARAH, MUELLER]

    def fuer_konto(self, konto: str) -> Any:
        ibkr = self

        class _Fokus:
            def __enter__(self) -> None:
                ibkr.fokus = konto

            def __exit__(self, *a: object) -> None:
                ibkr.fokus = None

        return _Fokus()

    def account_snapshot(self) -> Any:
        if self.fokus == self.kaputt:
            raise RuntimeError("timeout")
        return SimpleNamespace(
            cash=1.0,
            equity=2.0 if self.fokus == SARAH else 3.0,
            currency="USD",
            positions=[],
            account=self.fokus,
            fx_rate_usd=None,
            metrics=None,
        )


def test_schnappschuss_je_freigegebenem_konto_das_tws_nennt() -> None:
    teile = m._schnappschuesse_je_konto(_SnapIbkr((SARAH, MUELLER, FREI)))  # type: ignore[arg-type]
    assert teile is not None
    assert [(t["accountId"], t["equity"]) for t in teile] == [(SARAH, 2.0), (MUELLER, 3.0)]
    assert teile[0]["positions"] == [], "leeres Konto ist eine Aussage"


def test_ein_kaputtes_konto_fehlt_und_haelt_die_anderen_nicht_auf() -> None:
    teile = m._schnappschuesse_je_konto(_SnapIbkr((SARAH, MUELLER), kaputt=SARAH))  # type: ignore[arg-type]
    assert [t["accountId"] for t in teile or []] == [MUELLER]


def test_ohne_liste_kein_feld() -> None:
    assert m._schnappschuesse_je_konto(_SnapIbkr(None)) is None  # type: ignore[arg-type]


def test_heartbeat_traegt_account_snapshots_nur_wenn_gegeben() -> None:
    koerper: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        koerper.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "tradingAccountIds": [SARAH]})

    api = OrdertuneApiClient(
        base_url="https://advisory.example",
        token="t",
        connection_id="c",
        fingerprint="a" * 64,
    )
    api._client = httpx.Client(transport=httpx.MockTransport(handler), base_url="")
    ohne = api.heartbeat(cash=1, equity=2, currency="USD", positions=[], gateway_status="connected")
    teil = {"cash": 1.0, "equity": 2.0, "currency": "USD", "positions": [], "accountId": SARAH}
    api.heartbeat(
        cash=1,
        equity=2,
        currency="USD",
        positions=[],
        gateway_status="connected",
        account_snapshots=[teil],
    )
    assert "accountSnapshots" not in koerper[0], "interactive prueft .strict()"
    assert koerper[1]["accountSnapshots"] == [teil]
    assert ohne.konten == (SARAH,)


def test_heartbeat_uebernimmt_die_liste_nur_aus_lesbarer_antwort() -> None:
    src = Path(m.__file__).read_text(encoding="utf-8")
    assert (
        "if antwort.konto_gemeldet:\n"
        "            ibkr.set_trading_account(antwort.konto)\n"
        "            # ADV-12"
    ) in src
    assert "            ibkr.set_trading_accounts(antwort.konten)\n" in src


# ── Sendeweg ─────────────────────────────────────────────────────────────────


class _Ibkr:
    """Ein Login mit drei Konten, zwei freigegeben; Kapital je Konto."""

    def __init__(self, verwaltet: list[str] | None = None) -> None:
        self.konten = (SARAH, MUELLER)
        self.verwaltet = LOGIN if verwaltet is None else verwaltet
        self.fokus: str | None = None
        self.platziert: list[Any] = []
        self.equity_gelesen_fuer: list[str | None] = []

    def mehrkonten(self) -> tuple[str, ...] | None:
        return self.konten

    def managed_accounts(self) -> list[str]:
        return list(self.verwaltet)

    def fokus_setzen(self, konto: str | None) -> None:
        self.fokus = konto

    def trading_account(self) -> str | None:
        ok = self.fokus in self.konten and self.fokus in self.verwaltet
        return self.fokus if ok else None

    def get_live_equity(self) -> float:
        self.equity_gelesen_fuer.append(self.fokus)
        return {SARAH: 250_000.0, MUELLER: 1_000_000.0}.get(self.fokus or "", 0.0)

    def place_order(self, contract: Any, order: Any) -> Any:
        self.platziert.append((self.fokus, order))
        return SimpleNamespace(
            order=SimpleNamespace(orderId=4711 + len(self.platziert)),
            orderStatus=SimpleNamespace(status="PreSubmitted", filled=0),
            log=[],
        )


def _api(intents: list[dict[str, Any]]):
    results: list[dict[str, Any]] = []

    class Api:
        def get_pending(self):
            return SimpleNamespace(
                server_time="",
                pending=[
                    SimpleNamespace(
                        dispatch_id=f"disp-{i}",
                        order_intent=intent,
                        expires_at=None,
                        cancel_requested=False,
                    )
                    for i, intent in enumerate(intents)
                ],
                cancelling=[],
            )

        def ack_order(self, dispatch_id, *, broker_order_id, submitted_at):
            pass

        def result_order(self, dispatch_id, **kwargs):
            results.append({"dispatchId": dispatch_id, **kwargs})

    return Api(), results


_INTENT = {"symbol": "NBIS", "side": "buy", "qty": 1, "orderType": "day_limit", "lmtPrice": 98.5}


def test_jeder_auftrag_in_seinem_konto_mit_seinem_kapital(tmp_path: Any) -> None:
    kind = {"dispatchId": "kind-1", "side": "sell", "orderType": "stop", "qty": 1, "lmtPrice": 90.0}
    api, results = _api(
        [
            {**_INTENT, "targetAccountId": MUELLER, "attachedExits": [kind]},
            {**_INTENT, "targetAccountId": SARAH},
        ]
    )
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path))  # type: ignore[arg-type]
    assert [(f, o.account) for f, o in ibkr.platziert] == [
        (MUELLER, MUELLER),
        (MUELLER, MUELLER),
        (SARAH, SARAH),
    ]
    assert ibkr.equity_gelesen_fuer == [MUELLER, SARAH], "Kapital je Auftrag, im Fokus"
    assert results == []
    assert ibkr.fokus is None, "nach dem Durchlauf ist der Fokus geloest"


def test_nicht_freigegebenes_konto_wird_abgewiesen_samt_kindern(tmp_path: Any) -> None:
    kind = {"dispatchId": "kind-1", "side": "sell", "orderType": "stop", "qty": 1, "lmtPrice": 90.0}
    api, results = _api([{**_INTENT, "targetAccountId": FREI, "attachedExits": [kind]}])
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path))  # type: ignore[arg-type]
    assert ibkr.platziert == []
    assert {r["dispatchId"] for r in results} == {"disp-0", "kind-1"}
    assert all("account_mismatch" in r["error_message"] for r in results)


def test_auftrag_ohne_zielkonto_wird_abgewiesen(tmp_path: Any) -> None:
    api, results = _api([dict(_INTENT)])
    ibkr = _Ibkr()
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path))  # type: ignore[arg-type]
    assert ibkr.platziert == []
    assert [r["status"] for r in results] == ["rejected"]


def test_konto_das_tws_nicht_nennt_bleibt_liegen(tmp_path: Any) -> None:
    api, results = _api([{**_INTENT, "targetAccountId": SARAH}])
    ibkr = _Ibkr(verwaltet=[MUELLER])
    m._handle_pending(api, ibkr, {}, SubmittedStore(tmp_path))  # type: ignore[arg-type]
    assert ibkr.platziert == []
    assert results == [], "keine endgueltige Ablehnung, nur liegen lassen"
    assert ibkr.fokus is None
