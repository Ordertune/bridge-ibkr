"""HTTP-Client für /api/bridge/v1/*.

Alle 5 Bridge-Endpoints:
  - POST   /handshake
  - PUT    /heartbeat
  - GET    /orders/pending
  - PUT    /orders/{dispatch_id}/ack
  - PUT    /orders/{dispatch_id}/result

Auth-Chain-Header:
  Authorization: Bearer <TOKEN>
  X-Bridge-Fingerprint: <hex>
  X-Bridge-Instance: <kennung dieses Prozesses>   (T1-277)
  X-Bridge-Version: <version>

WIRE-FORMAT (T1-78)
-------------------
Jeder Request-Body ist camelCase. Das ist der Vertrag mit der Plattform und
gilt auch hier, wo die Sprache snake_case nahelegt — Feldnamen gehören zum
Protokoll, nicht zum Stil der jeweiligen Seite.

Das ist nicht Kosmetik. v0.1.0 schickte `filled_qty`/`avg_fill_price`, die
Plattform erwartete `fillQty`/`fillPrice`, und weil dort jedes Feld optional
war, hat der Server mit 200 geantwortet und Menge wie Preis als NULL
geschrieben. Kein Fehler, keine Warnung, monatelang. Die Serverschemata sind
seit T1-78 `.strict()`; dieselbe Abweichung ist jetzt ein lautes 422.

Deshalb liegt die Übersetzung aus Broker-Objekten in das Drahtformat
ausschliesslich hier an der Grenze (`_wire_position`, `heartbeat`,
`result_order`). `main.py` reicht natürliche Python-Objekte herein. Der
Vertragstest prüft genau diese Grenze gegen die Fixtures unter
tests/contract/.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from . import __version__
from .instance_id import instanzkennung
from .trading_account import HeartbeatAntwort, antwort_aus_json

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 15.0
MAX_RETRIES = 3
RETRY_BACKOFF_S = (0.5, 1.5, 3.0)  # Exponential-ish

# HTTP-Status-Codes die niemals retryable sind (4xx-Client-Fehler außer 429;
# 429 hat seit T1-499 einen eigenen Weg, siehe RateLimited)
_NON_RETRYABLE = {400, 401, 403, 404, 409, 410, 422}

# Antwortkörper, den wir bei einem harten Fehler ins Log heben. Die Plattform
# antwortet mit {code, message}; ohne das sieht der Nutzer nur "422
# Unprocessable Entity" und hat keine Chance, den Grund zu erkennen.
_ERROR_BODY_MAX_CHARS = 400


def _log_error_body(method: str, url: str, r: httpx.Response) -> None:
    """Hebt den Fehlerkörper der Plattform ins Log, bevor wir werfen."""
    try:
        body = r.text[:_ERROR_BODY_MAX_CHARS]
    except Exception:  # pragma: no cover - defensiv
        body = "<unreadable>"
    log.error("http %s %s -> %d: %s", method, url, r.status_code, body)
    if r.status_code == 422:
        log.error(
            "A 422 means this Bridge build and the platform disagree on the "
            "message format. Restarting will not fix it. Update the Bridge to "
            "the current release: "
            "https://github.com/Ordertune/bridge-ibkr/releases/latest"
        )


# T1-499 — wie lange ein 429 abgewartet wird, bevor wir aufgeben.
#
# Bis 0.38.1 galt ein 429 wie ein 5xx: drei Versuche in 0,5 s und 1,5 s
# Abstand. Die Plattform zaehlt aber je Minute; nach zwei Sekunden ist das
# Fenster genauso voll wie vorher. Am 2026-12-09 gingen so rund 20
# Zustandsmeldungen eines Abgleichs verloren, jede nach drei sinnlosen
# Versuchen. Jetzt gilt die Angabe der Plattform (`Retry-After`): kurze
# Wartezeiten warten wir ab, laengere geben wir sofort an den Aufrufer
# zurueck, der den Rest auf seinen naechsten Takt legt.
RATE_LIMIT_MAX_WAIT_S = 5.0
RATE_LIMIT_DEFAULT_RETRY_AFTER_S = 60.0


class RateLimited(httpx.HTTPStatusError):
    """T1-499 — die Plattform hat „langsamer" gesagt (HTTP 429).

    Unterklasse von `HTTPStatusError`, damit jeder bestehende Aufrufer, der
    Statusfehler faengt oder nach `response.status_code` fragt, unveraendert
    weiterarbeitet. Wer mehr weiss, liest `retry_after`.
    """

    def __init__(self, response: httpx.Response, retry_after: float) -> None:
        super().__init__(
            f"Rate limited by Ordertune (retry after {retry_after:.0f}s)",
            request=response.request,
            response=response,
        )
        self.retry_after = retry_after


def _retry_after_s(r: httpx.Response) -> float:
    """`Retry-After` in Sekunden; ohne verwertbare Angabe eine Minute."""
    raw = r.headers.get("retry-after")
    try:
        value = float(raw) if raw is not None else RATE_LIMIT_DEFAULT_RETRY_AFTER_S
    except ValueError:
        value = RATE_LIMIT_DEFAULT_RETRY_AFTER_S
    return max(0.0, value)


def _request_with_retry(
    method: str,
    client: httpx.Client,
    url: str,
    **kwargs: Any,
) -> httpx.Response:
    """HTTP-Request mit Retry auf 5xx + Network-Errors. 4xx = fail-fast."""
    last_exc: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            r = client.request(method, url, **kwargs)
            if r.status_code in _NON_RETRYABLE:
                _log_error_body(method, url, r)
                r.raise_for_status()
                return r
            if r.status_code == 429:
                warte = _retry_after_s(r)
                if warte <= RATE_LIMIT_MAX_WAIT_S and attempt < MAX_RETRIES - 1:
                    log.info(
                        "http %s %s -> 429, waiting %.1fs as Ordertune asked",
                        method, url, warte,
                    )
                    time.sleep(warte)
                    continue
                # Kein Fehler der Bridge und keiner der Plattform: ein Hinweis,
                # langsamer zu werden. Deshalb Warnung, nicht ERROR.
                log.warning(
                    "http %s %s -> 429, Ordertune asks to slow down for %.0fs",
                    method, url, warte,
                )
                raise RateLimited(r, warte)
            if r.status_code >= 500:
                log.warning(
                    "http %s %s -> %d (attempt %d/%d, retrying)",
                    method, url, r.status_code, attempt + 1, MAX_RETRIES,
                )
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_BACKOFF_S[attempt])
                    continue
                _log_error_body(method, url, r)
                r.raise_for_status()
            r.raise_for_status()
            return r
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            log.warning(
                "http %s %s network-error (attempt %d/%d): %s",
                method, url, attempt + 1, MAX_RETRIES, exc,
            )
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_BACKOFF_S[attempt])
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError("unreachable")


# ── Broker → Drahtformat ────────────────────────────────────────────────────

# Die Plattform erwartet ein enges Vokabular für den Gateway-Zustand. Der
# IBKR-Client kennt nur verbunden/getrennt.
_GATEWAY_STATUS_WIRE = {
    "connected": "ok",
    "disconnected": "down",
    "reconnecting": "reconnecting",
}


def _wire_timestamp(value: str | None) -> str | None:
    """Zeitstempel in die kanonische Z-Form bringen.

    `datetime.now(timezone.utc).isoformat()` liefert in Python
    "2026-08-12T13:31:04.512000+00:00". Die Plattform validiert gegen die
    Z-Form und weist den Offset ab — jeder Ack und jedes Fill-Ergebnis wäre
    mit 422 abgelehnt worden. Gefunden hat das erst der Vertragstest, weil
    beide Seiten für sich genommen völlig plausibel aussahen.
    """
    if value is None:
        return None
    return value.replace("+00:00", "Z")


def _opt_float(value: Any) -> float | None:
    """None bleibt None — 0.0 wäre eine Behauptung, die wir nicht belegen können."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _wire_position(p: dict[str, Any]) -> dict[str, Any]:
    """IBKR-Portfoliozeile → positionSchema der Plattform.

    Bewusst explizit statt einer Schleife über die Schlüssel: das Serverschema
    ist strict, jedes zusätzliche Feld wäre ein 422.

    T1-122 — `market_price` gehört jetzt dazu. Bis 0.17.x stand hier

        „`market_price` gehört absichtlich nicht dazu — die Plattform rechnet
        ihren Marktwert selbst."

    Der Satz war richtig, solange die Plattform einen aktuellen Kurs hatte. Sie
    hatte keinen: ihre Kurstabelle wird von einem Cron gefüllt, der nur Symbole
    aktualisiert, die er schon kennt, und ein am selben Morgen gekauftes Papier
    stand dort mit dem Kurs seiner letzten Haltezeit. Am 2026-08-24 war das für
    TER ein Kurs vom 22. Juni — 63 Tage alt, 457,00 gegen 355,30 in TWS —
    während diese Zeile hier den echten Kurs las und wegwarf.

    Die Währung reist mit, ohne `Usd` im Feldnamen. `marketValueUsd` und
    `avgEntryPriceUsd` tragen die Einheit im Namen und sind bei einem
    Nicht-Dollar-Kontrakt schlicht falsch; das ist die Falle aus T1-85
    (`cashUsd`/`equityUsd`), und sie wird hier nicht ein drittes Mal gebaut.
    """
    row: dict[str, Any] = {
        "symbol": p["symbol"],
        "qty": float(p.get("qty") or 0.0),
        "avgEntryPriceUsd": _opt_float(p.get("avg_cost")),
        "marketValueUsd": _opt_float(p.get("market_value")),
        "unrealizedPlUsd": _opt_float(p.get("unrealized_pnl")),
        # `None` heisst „IBKR liefert dazu keinen Kurs" — nicht abonniertes
        # Instrument, `_opt` hat aus `nan` bereits `None` gemacht. Eine
        # erfundene 0 waere ein Kurs, den niemand kennt. Anders als beim Konto
        # wird das Feld NICHT weggelassen: die Plattform unterscheidet
        # „weggelassen" (Bridge vor 0.18.0) von `null` (kein Kurs verfuegbar),
        # und diese Bridge kann die zweite Aussage machen.
        "lastPrice": _opt_float(p.get("market_price")),
    }
    # Die Waehrung nur, wenn IBKR eine nennt. Sie kommt aus dem Kontrakt und
    # fehlt praktisch nie — aber „praktisch nie" ist kein Grund, einen
    # Leerstring auf die Leitung zu legen, den das Serverschema als
    # ISO-4217-Code ablehnt.
    currency = p.get("currency")
    if currency:
        row["lastPriceCurrency"] = str(currency).strip().upper()
    # T1-107: weglassen statt `null` senden, wenn IBKR ausnahmsweise kein
    # Konto liefert. Dieselbe Entscheidung wie bei `positions` in T1-99 —
    # Unwissen sagt man durch Weglassen, sonst gibt es zwei Nullwerte mit
    # verschiedener Bedeutung. Das Serverschema fuehrt das Feld optional.
    account = p.get("account")
    if account:
        row["accountId"] = str(account)
    return row


@dataclass
class BridgePendingOrder:
    dispatch_id: str
    order_intent: dict[str, Any]
    expires_at: str | None
    cancel_requested: bool


@dataclass
class BridgePendingResponse:
    server_time: str
    pending: list[BridgePendingOrder]
    cancelling: list[str]  # dispatch_ids


def snapshot_body(
    cash: float,
    equity: float,
    currency: str | None,
    positions: list[dict[str, Any]] | None,
    *,
    account: str | None = None,
    fx_rate_usd: float | None = None,
    managed_accounts: list[str] | None = None,
    account_metrics: dict[str, float] | None = None,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ein Kontoschnappschuss in Leitungsform.

    ADV-12: eigene Funktion, weil ein Bridge-Login ihn je Konto wiederholt
    (`accountSnapshots`), im selben Format wie `accountSnapshot`.
    """
    snapshot: dict[str, Any] = {
        "cash": float(cash),
        "equity": float(equity),
        "currency": currency,
    }
    # T1-99: `positions=None` heisst „ich weiss es gerade nicht", und die
    # einzige Art, das auf der Leitung zu sagen, ist das Feld wegzulassen.
    # Ein leeres Array heisst „das Konto haelt nichts" — eine Aussage, die
    # auf der Plattform Positionen schliesst. Die beiden zu verwechseln hat
    # am 2026-08-18 zwei echte Positionen aus den Buechern genommen.
    #
    # Setzt eine Plattform-Version voraus, die das Feld optional fuehrt
    # (t1 ab T1-99). Gegen eine aeltere gaebe es hier ein 422.
    if positions is not None:
        snapshot["positions"] = [_wire_position(p) for p in positions]
    # T1-107: WER hier spricht.
    #
    # Nicht redundant zur Kennung je Position: ein leergeraeumtes Konto
    # liefert `positions: []` und damit null Zeilenkennungen — ohne dieses
    # Feld waere dieser Koerper von „alte Bridge" nicht unterscheidbar.
    # Ausserdem stammen `cash`, `equity` und `currency` ohnehin aus einer
    # Kontoabfrage ohne Kontoargument, sind also Aussagen ueber die
    # Verbindung.
    #
    # Weggelassen, wenn `_trading_account()` nichts liefert — das ist der
    # Mehrkonten-Fall, in dem die Bridge ausdruecklich nicht raet.
    if account:
        snapshot["accountId"] = account
    # T1-252 — der GEDREHTE Kurs: `equity * fxRateUsd` ist der Depotwert
    # in USD. Weggelassen, wenn er sich nicht zweifelsfrei bilden liess;
    # die Plattform blockiert dann wie vor T1-252.
    #
    # Das Feld ist bewusst OPTIONAL auf der Leitung. Eine aeltere Plattform
    # kennt es nicht und ignoriert es, eine neuere sieht sein Fehlen als
    # „kein Kurs" — beides ist der Zustand von heute. Deshalb braucht
    # dieser Vorgang keinen Stichtag und keinen Zwang zur Aktualisierung;
    # im Feld laufen 0.22.0 bis 0.30.0.
    if fx_rate_usd is not None:
        snapshot["fxRateUsd"] = float(fx_rate_usd)
    # T1-276 — ALLE Konten unter diesem Login, nicht nur das Handelskonto.
    #
    # Die Ergaenzung zu `accountId` oben: dort steht, WO gehandelt wird (und
    # bei mehreren verwalteten Konten ausdruecklich nichts), hier steht, WAS
    # unter dem Login haengt. Erst beide zusammen trennen „alte Fassung" von
    # „mehrere Konten" — bis T1-276 trug ein fehlendes `accountId` beides.
    #
    # `None` heisst „nicht erhoben" und wird weggelassen, ein leeres Array
    # ist eine Aussage. Setzt eine Plattform ab T1-276 voraus; gegen eine
    # aeltere gaebe es ein 422, weil der Koerper dort `.strict()` geprueft
    # wird. Deshalb geht die Plattform zuerst live.
    if managed_accounts is not None:
        snapshot["managedAccounts"] = list(managed_accounts)
    # T1-335 — Margin und Tagesergebnis fuer die Portfolio-Seite.
    #
    # Nur die Felder, die IBKR geliefert hat; ein leeres Objekt wird gar
    # nicht erst gesendet. Setzt eine Plattform ab T1-335 voraus, denn der
    # Koerper wird dort `.strict()` geprueft und eine aeltere antwortet mit
    # 422. Deshalb geht die Plattform zuerst live.
    if account_metrics:
        snapshot["accountMetrics"] = {
            k: float(v) for k, v in account_metrics.items()
        }
    if capabilities is not None:
        snapshot["capabilities"] = capabilities
    return snapshot


class OrdertuneApiClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        connection_id: str,
        fingerprint: str,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._connection_id = connection_id
        self._client = httpx.Client(
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Bridge-Fingerprint": fingerprint,
                # T1-277: hier und nicht je Aufruf. Die Kopfzeile gehoert auf
                # JEDE Anfrage — Herzschlag, Handshake, Auftrags-Poll, ACK und
                # Ergebnis —, und als Vorgabe des Clients kann kein kuenftiger
                # Endpunkt sie vergessen.
                #
                # Eine Zaehlung, die nur am Herzschlag haengt, waere durch
                # Weglassen des Herzschlags umgehbar: Poll und Herzschlag sind
                # getrennte Endpunkte, und wer nur pollt, bekommt weiter Auftraege.
                "X-Bridge-Instance": instanzkennung(),
                "X-Bridge-Version": __version__,
                "User-Agent": f"ordertune-bridge-ibkr/{__version__}",
            },
        )

    def close(self) -> None:
        self._client.close()

    # ── Endpoints ──────────────────────────────────────────────────────────

    def handshake(
        self,
        capabilities: dict[str, Any] | None = None,
        managed_accounts: list[str] | None = None,
    ) -> dict[str, Any]:
        """POST /handshake → {bridgeVersion, capabilities?}

        `connection_id` wird NICHT mitgeschickt: der Token löst die Verbindung
        serverseitig auf, ein zweiter Bezeichner im Körper wäre eine Quelle für
        Widersprüche. v0.1.0 schickte ihn und liess `bridgeVersion` weg; die
        API weist einen solchen Körper mit 422 ab, weshalb ein 0.1.0-Client
        den Handshake nicht abschliessen kann.
        """
        body: dict[str, Any] = {"bridgeVersion": __version__}
        if capabilities is not None:
            body["capabilities"] = capabilities
        # T1-276: dieselbe Ueberlegung wie bei `capabilities` — der Handshake
        # liegt VOR dem ersten Herzschlag, und ohne diese Stelle waere die
        # Depotzahl in der ersten Minute jeder Verbindung unbekannt.
        #
        # `None` heisst „nicht erhoben" und wird weggelassen; eine leere Liste
        # ist eine Aussage und wird gesendet. Dieselbe Regel wie bei `positions`
        # im Herzschlag, und aus demselben Grund (T1-99).
        if managed_accounts is not None:
            body["managedAccounts"] = list(managed_accounts)
        r = _request_with_retry(
            "POST", self._client,
            f"{self._base}/api/bridge/v1/handshake",
            json=body,
        )
        return r.json()

    def heartbeat(
        self,
        cash: float,
        equity: float,
        currency: str | None,
        positions: list[dict[str, Any]] | None,
        gateway_status: str,
        capabilities: dict[str, Any] | None = None,
        cpu_load: float | None = None,
        account: str | None = None,
        open_orders_report: tuple[list[dict[str, Any]], bool] | None = None,
        export_status: dict[str, Any] | None = None,
        fx_rate_usd: float | None = None,
        managed_accounts: list[str] | None = None,
        account_metrics: dict[str, float] | None = None,
        write_access: str | None = None,
        account_snapshots: list[dict[str, Any]] | None = None,
    ) -> HeartbeatAntwort:
        """PUT /heartbeat → {bridgeVersion, gatewayStatus, accountSnapshot{...}}

        `cpuLoad` ist optional und wird standardmässig NICHT gesendet. Es ist
        Telemetrie von Hardware, die uns nicht gehört, und niemand auf der
        Plattform liest sie.

        T1-85: `cash` und `equity` hiessen bis 0.2.x `cashUsd` und `equityUsd`.
        Die Einheit stand im Feldnamen und wurde nirgends geprüft — bei einem
        EUR-Konto war sie schlicht falsch. `currency` ist Pflicht auf der
        Leitung und darf `null` sein: das heisst „der Client konnte sie nicht
        eindeutig bestimmen", nicht „ist schon USD".
        """
        snapshot = snapshot_body(
            cash,
            equity,
            currency,
            positions,
            account=account,
            fx_rate_usd=fx_rate_usd,
            managed_accounts=managed_accounts,
            account_metrics=account_metrics,
            capabilities=capabilities,
        )
        body: dict[str, Any] = {
            "bridgeVersion": __version__,
            "gatewayStatus": _GATEWAY_STATUS_WIRE.get(gateway_status, gateway_status),
            "accountSnapshot": snapshot,
        }
        # ADV-12 — je freigegebenem Konto eines Bridge-Logins ein Schnappschuss.
        # Nur gesetzt, wenn die Plattform `tradingAccountIds` geschickt hat;
        # interactive.ordertune.com prueft den Koerper `.strict()` und kennt
        # das Feld nicht.
        if account_snapshots is not None:
            body["accountSnapshots"] = account_snapshots
        # T1-249 — was der TWS-Export tatsaechlich hergibt.
        #
        # Bisher lief der Leser auf dem Rechner des Kunden und schrieb ins
        # dortige Protokoll. Die Plattform wusste nichts davon: ein Kunde ohne
        # eingerichteten Export sah aus wie einer ohne Nachtgeschaefte. Und der
        # schlimmste Fall — die TWS exportiert ein ANDERES Konto als die Bridge
        # verbindet — blieb ebenfalls lokal, waehrend die Bereitschaftspruefung
        # „ok" sagte und keine einzige Fuellung nachgetragen wurde.
        #
        # Gemeldet wird eine MESSUNG, kein Urteil: was gelesen wurde, wie viel
        # davon uns gehoerte, und wann. Ob das gut ist, entscheidet die
        # Plattform. Ein bridge-seitiges „alles in Ordnung" waere dieselbe
        # Fehlerklasse wie die Bereitschaftspruefung, die es schon einmal war.
        if export_status is not None:
            body["exportStatus"] = export_status
        # T1-405 — darf diese Verbindung in TWS Auftraege stellen?
        #
        # Die Messung aus T1-101 B-2 stand bis 0.35.1 nur im lokalen Fenster.
        # Die Plattform sagte daneben „Setup complete", auch wenn TWS mit
        # Read-Only-API jeden Auftrag abgewiesen haette. `None` laesst das Feld
        # weg. Setzt eine Plattform ab T1-405 voraus: der Koerper ist dort
        # `.strict()`, eine aeltere antwortet mit 422. Deshalb geht die
        # Plattform zuerst live.
        if write_access is not None:
            body["writeAccess"] = write_access
        if cpu_load is not None:
            body["cpuLoad"] = float(cpu_load)
        # T1-114 — der Rueckbericht: was IBKR gerade an EIGENEN Auftraegen
        # fuehrt, mit OCA-Gruppe, Zeitbedingung und Limit.
        #
        # `None` heisst „nicht erhoben" und laesst das Feld weg; eine leere
        # Liste heisst „keine offenen Auftraege" und ist eine Aussage. Dieselbe
        # Unterscheidung wie bei `positions` seit T1-99 — sie zu verwechseln
        # hat dort zwei echte Positionen aus den Buechern genommen.
        #
        # T1-312: `openOrdersTruncated` reist als Geschwisterfeld und NUR
        # zusammen mit der Liste. Ein Flag ohne Liste waere eine Aussage ueber
        # nichts. Erwogen und verworfen war, `openOrders` in ein Objekt mit
        # `items` und `truncated` zu verwandeln — ausdrucksstaerker, aber es
        # bricht jede Gegenstelle, die die alte Form kennt.
        if open_orders_report is not None:
            auftraege, gekuerzt = open_orders_report
            body["openOrders"] = auftraege
            body["openOrdersTruncated"] = gekuerzt

        r = _request_with_retry(
            "PUT", self._client,
            f"{self._base}/api/bridge/v1/heartbeat",
            json=body,
        )
        # T1-414: die Antwort traegt das Handelskonto. Eine unlesbare Antwort
        # heisst „nichts gesagt", nicht „kein Konto".
        try:
            return antwort_aus_json(r.json())
        except ValueError:
            return antwort_aus_json(None)

    def get_pending(self) -> BridgePendingResponse:
        r = _request_with_retry(
            "GET", self._client,
            f"{self._base}/api/bridge/v1/orders/pending",
        )
        data = r.json()
        return BridgePendingResponse(
            server_time=data.get("serverTime", ""),
            pending=[
                BridgePendingOrder(
                    dispatch_id=row["dispatchId"],
                    order_intent=row["orderIntent"],
                    expires_at=row.get("expiresAt"),
                    cancel_requested=row.get("cancelRequested", False),
                )
                for row in data.get("pending", [])
            ],
            cancelling=[c["dispatchId"] for c in data.get("cancelling", [])],
        )

    def get_unresolved(self) -> list[dict[str, Any]]:
        """T1-98: GET /orders/unresolved → was die Plattform als offen fuehrt.

        Die fehlende Haelfte des Abgleichs. Bis hierher kannte die Bridge nur,
        was sie in ihrer EIGENEN Sitzung abgeschickt hatte — und nach einem
        Neustart war das nichts. Sie protokollierte "Re-mapped 4 open orders"
        und hatte keine Zahl, gegen die sie die Vier haette halten koennen.

        Setzt t1 mit T1-98 voraus. Gegen eine aeltere Plattform antwortet der
        Weg mit 404; der Aufrufer behandelt das als "keine Sollmenge" und
        entscheidet dann nichts.
        """
        r = _request_with_retry(
            "GET", self._client,
            f"{self._base}/api/bridge/v1/orders/unresolved",
        )
        data = r.json()
        rows = data.get("unresolved", [])
        return rows if isinstance(rows, list) else []

    def ack_order(
        self,
        dispatch_id: str,
        broker_order_id: int | str | None = None,
        submitted_at: str | None = None,
        picked_at: str | None = None,
    ) -> None:
        """PUT /orders/{id}/ack → {brokerOrderId?, submittedAtClient?, pickedAtClient?}

        Die Broker-Order-Nummer wird bereits hier übergeben, nicht erst mit dem
        Ergebnis. Bricht die Bridge zwischen Platzierung und Ergebnis ab, bleibt
        die Order sonst nicht zuordenbar.
        """
        body: dict[str, Any] = {}
        if broker_order_id is not None:
            body["brokerOrderId"] = str(broker_order_id)
        if submitted_at is not None:
            body["submittedAtClient"] = _wire_timestamp(submitted_at)
        if picked_at is not None:
            body["pickedAtClient"] = _wire_timestamp(picked_at)
        _request_with_retry(
            "PUT", self._client,
            f"{self._base}/api/bridge/v1/orders/{dispatch_id}/ack",
            json=body,
        )

    def report_external_execution(self, body: dict[str, Any]) -> bool:
        """T1-94: POST /executions/external — eine Ausfuehrung, die nicht von uns ist.

        Gibt zurueck, ob die Plattform sie NEU gebucht hat. `False` heisst in
        aller Regel „kannten wir schon" und ist der Normalfall: die Bridge
        fragt im Minutentakt ab, und nach einem Neustart ist ihr Gedaechtnis
        leer. Die Entdopplung liegt auf dem Server, weil nur er den Neustart
        ueberlebt.

        Der Koerper wird hier NICHT umgebaut — er kommt fertig aus
        `external_execution_bodies`, damit die Auswahl an einer Stelle liegt
        und dort ohne Netz pruefbar ist.
        """
        response = _request_with_retry(
            "POST", self._client,
            f"{self._base}/api/bridge/v1/executions/external",
            json=body,
        )
        try:
            return bool(response.json().get("stored"))
        except Exception:  # pragma: no cover - defensiv, nie handelskritisch
            return False

    def result_order(
        self,
        dispatch_id: str,
        status: str,
        fill_qty: float | None = None,
        fill_price: float | None = None,
        commission_usd: float | None = None,
        filled_at: str | None = None,
        reason_code: str | None = None,
        error_message: str | None = None,
        broker_order_id: int | str | None = None,
        broker_confirmed_end: bool | None = None,
    ) -> None:
        """PUT /orders/{id}/result → Ausführungsergebnis.

        status: submitting | working | filled | partial | cancelled | rejected | expired
        reason_code: warum NICHT ausgeführt wurde — limit_not_reached, expired,
            cancelled_by_user, insufficient_funds, rejected_by_broker,
            no_market_data, sizing_drift, position_not_held, other.

        `fill_qty` ist das Feld, aus dem die Plattform den Bestand je Strategie
        führt. Ohne diese Zahl weiss niemand, wie viele Stücke einer Strategie
        gehören, und ein späterer Exit verkauft die falsche Menge.

        `broker_confirmed_end` (T1-96, ab 0.4.0): hat IBKR das Ende dieses
        Auftrags bestätigt? Die Plattform hängt daran ihren Riegel gegen
        Doppelaufträge: ohne Aussage bleibt gesperrt. Weggelassen heisst
        deshalb „weiss ich nicht", nicht „nein" — genau so verhält sich auch
        eine ältere Bridge, die das Feld gar nicht kennt.

        Eine Aussage gibt es bei genau zwei Zuständen: `cancelled` (dort
        entscheidet `cancel_is_genuine`, ob IBKR den Storno bestätigt hat) und
        seit T1-137 `rejected` — eine Ablehnung IST ein belegtes Ende, es ist
        nichts hinausgegangen. Bei allen anderen bleibt es None; ein Feld, das
        mehr behauptet als geprüft wurde, wäre derselbe Fehler in Grün.

        `reason_code` (T1-137): kommt aus dem Protokoll des Auftrags, nicht aus
        Zustand und Ordertyp. `cancelled_by_user` darf nur stehen, wo eine
        Handlung des Nutzers belegt ist — am 2026-08-31 stand es an vier
        Aufträgen, die IBKR wegen fehlender Deckung abgewiesen hatte.
        """
        body: dict[str, Any] = {"status": status}
        if broker_order_id is not None:
            body["brokerOrderId"] = str(broker_order_id)
        if fill_qty is not None:
            body["fillQty"] = float(fill_qty)
        if fill_price is not None:
            body["fillPrice"] = float(fill_price)
        if commission_usd is not None:
            body["commissionUsd"] = float(commission_usd)
        if filled_at is not None:
            body["filledAtClient"] = _wire_timestamp(filled_at)
        if reason_code is not None:
            body["reasonCode"] = reason_code
        if error_message is not None:
            body["errorMessage"] = error_message[:500]
        if broker_confirmed_end is not None:
            body["brokerConfirmedEnd"] = bool(broker_confirmed_end)
        _request_with_retry(
            "PUT", self._client,
            f"{self._base}/api/bridge/v1/orders/{dispatch_id}/result",
            json=body,
        )
