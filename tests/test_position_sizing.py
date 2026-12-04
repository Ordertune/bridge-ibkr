from ordertune_bridge_ibkr.position_sizing import (
    SizingConfig,
    recompute_qty,
    sizing_drift_exceeds_threshold,
)


def test_recompute_full_equity():
    cfg = SizingConfig(equity_mode="full_equity", position_size_pct=3.0, base_equity_amount=None)
    # 415000 * 0.03 / 226.5 ≈ 55
    assert recompute_qty(cfg, entry_price=226.5, live_equity=415_000) == 55


def test_recompute_fixed_base_ignores_live_equity():
    cfg = SizingConfig(equity_mode="fixed_base", position_size_pct=3.0, base_equity_amount=50_000)
    # 50000 * 0.03 / 100 = 15 (ignoriert live_equity)
    assert recompute_qty(cfg, entry_price=100, live_equity=999_999) == 15


def test_recompute_zero_price_returns_zero():
    cfg = SizingConfig(equity_mode="full_equity", position_size_pct=3.0, base_equity_amount=None)
    assert recompute_qty(cfg, entry_price=0, live_equity=100_000) == 0


def test_drift_within_threshold():
    assert not sizing_drift_exceeds_threshold(server_qty=100, recomputed_qty=104)
    assert not sizing_drift_exceeds_threshold(server_qty=100, recomputed_qty=96)


def test_drift_exceeds_threshold():
    assert sizing_drift_exceeds_threshold(server_qty=100, recomputed_qty=106)
    assert sizing_drift_exceeds_threshold(server_qty=100, recomputed_qty=94)


def test_drift_zero_server_qty():
    # Server sagt 0 aber Bridge computet nicht-0 → drift = True
    assert sizing_drift_exceeds_threshold(server_qty=0, recomputed_qty=5)
    assert not sizing_drift_exceeds_threshold(server_qty=0, recomputed_qty=0)


# ── T1-481: Dezimalwert statt gerundeter Menge ─────────────────────────────
#
# Anlassfall 04.12.2026, SWK Peak Reload - Large Cap, 0,5 %, Limit 105.73:
# Server rechnete mit 95153.49 → 4.4998 → 4, die Bridge mit 95157.40 →
# 4.5000 → 5. Die alte Regel lehnte ab (25 % „Drift“ bei 3,91 $ Unterschied).

from ordertune_bridge_ibkr.position_sizing import sizing_drift_message

_SWK_CONF = {
    "equityMode": "full_equity",
    "positionSizePct": 0.5,
    "baseEquityAmount": None,
    "entryPriceReference": 105.73,
    "serverEquityAsOf": "2026-12-04T08:10:46.132Z",
}


def test_swk_rundungskante_geht_mit_dezimalwert_durch():
    conf = {**_SWK_CONF, "serverRawQty": 95153.49436196635 * 0.005 / 105.73}
    assert sizing_drift_message(4, conf, 95157.40) is None


def test_swk_ohne_dezimalwert_bleibt_die_alte_regel():
    # Server ohne T1-481: gleiche Ablehnung und gleicher Text wie bisher.
    msg = sizing_drift_message(4, dict(_SWK_CONF), 95157.40)
    assert msg == "Server-Menge 4, hier neu berechnet 5 bei Depotwert 95157.40."


def test_veralteter_depotwert_wird_weiter_abgelehnt():
    # Server rechnete mit 100k, das Konto hat inzwischen 90k: 10 % weniger.
    conf = {**_SWK_CONF, "serverRawQty": 100_000 * 0.005 / 105.73}
    msg = sizing_drift_message(5, conf, 90_000)
    assert msg is not None
    assert msg.startswith("Server-Menge 5 (4.73), hier neu berechnet 4.26 bei Depotwert 90000.00")


def test_grenze_fuenf_prozent():
    conf = {**_SWK_CONF, "serverRawQty": 10.0}
    eq_fuer = lambda raw: raw * 105.73 / 0.005
    assert sizing_drift_message(10, conf, eq_fuer(10.49)) is None
    assert sizing_drift_message(10, conf, eq_fuer(9.51)) is None
    assert sizing_drift_message(10, conf, eq_fuer(10.51)) is not None
    assert sizing_drift_message(10, conf, eq_fuer(9.49)) is not None


def test_fester_betrag_vergleicht_gegen_den_festen_betrag():
    conf = {
        **_SWK_CONF,
        "equityMode": "fixed_base",
        "baseEquityAmount": 50_000.0,
        "serverRawQty": 50_000 * 0.005 / 105.73,
    }
    # Der Live-Depotwert spielt bei festem Betrag keine Rolle.
    assert sizing_drift_message(2, conf, 999_999) is None


def test_unbrauchbarer_dezimalwert_faellt_auf_die_alte_regel_zurueck():
    for kaputt in (0, -1, "x", None, float("nan")):
        conf = {**_SWK_CONF, "serverRawQty": kaputt}
        assert sizing_drift_message(4, conf, 95157.40) is not None, kaputt
