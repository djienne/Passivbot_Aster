"""Aster connector tests for foundation and phase-2 REST behavior."""

from __future__ import annotations

import copy
import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ccxt.base.errors import NetworkError, RateLimitExceeded

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from exchanges.aster import AsterBot
from exchanges.aster_ws import AsterWebsocketConfig, AsterWebsocketManager, _exponential_backoff_delay
from exchanges.aster_rest import (
    ASTER_DEFAULT_BASE_URL,
    ASTER_DEFAULT_WS_URL,
    ASTER_USER_TRADES_WINDOW_MS,
    AsterAPIError,
    AsterConfiguration,
    AsterExecutionStatusUnknown,
    AsterRestClient,
    _extract_error_details,
    translate_aster_exchange_info,
)
from fill_events_manager import _build_fetcher_for_bot
from utils import get_quote, load_markets


SAMPLE_EXCHANGE_INFO = {
    "timezone": "UTC",
    "serverTime": 1710000000000,
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "status": "TRADING",
            "contractType": "PERPETUAL",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "pricePrecision": 1,
            "quantityPrecision": 3,
            "filters": [
                {"filterType": "PRICE_FILTER", "minPrice": "0.1", "maxPrice": "1000000", "tickSize": "0.1"},
                {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        },
        {
            "symbol": "ETHUSDT",
            "status": "TRADING",
            "contractType": "PERPETUAL",
            "baseAsset": "ETH",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "pricePrecision": 2,
            "quantityPrecision": 2,
            "filters": [
                {"filterType": "PRICE_FILTER", "minPrice": "0.01", "maxPrice": "1000000", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "minQty": "0.01", "maxQty": "1000", "stepSize": "0.01"},
                {"filterType": "MIN_NOTIONAL", "notional": "10"},
            ],
        },
    ],
}

TEST_CONFIG = {
    "live": {
        "user": "aster_test",
        "approved_coins": {"long": ["BTC", "ETH"], "short": []},
        "ignored_coins": {"long": [], "short": []},
        "empty_means_all_approved": False,
        "minimum_coin_age_days": 0,
        "max_memory_candles_per_symbol": 1000,
        "max_disk_candles_per_symbol_per_tf": 1000,
        "inactive_coin_candle_ttl_minutes": 10,
        "memory_snapshot_interval_minutes": 30,
        "auto_gs": True,
        "leverage": 10,
        "time_in_force": "good_till_cancelled",
        "pnls_max_lookback_days": 30,
        "dry_run": False,
        "dry_run_wallet": 10000.0,
        "hedge_mode": False,
        "execution_delay_seconds": 2,
        "filter_by_min_effective_cost": True,
        "forced_mode_long": "",
        "forced_mode_short": "",
        "market_orders_allowed": True,
        "max_n_cancellations_per_batch": 5,
        "max_n_creations_per_batch": 3,
        "max_n_restarts_per_day": 10,
        "max_warmup_minutes": 0,
        "price_distance_threshold": 0.002,
        "warmup_ratio": 0.2,
    },
    "bot": {
        "long": {
            "n_positions": 1,
            "total_wallet_exposure_limit": 1.0,
            "ema_span_0": 60,
            "ema_span_1": 60,
            "entry_initial_qty_pct": 0.1,
            "entry_initial_ema_dist": 0.01,
            "entry_grid_spacing_pct": 0.01,
            "entry_grid_spacing_we_weight": 0,
            "entry_grid_spacing_log_weight": 0,
            "entry_grid_spacing_log_span_hours": 24,
            "entry_grid_double_down_factor": 0.1,
            "entry_trailing_grid_ratio": -1,
            "entry_trailing_retracement_pct": 0,
            "entry_trailing_threshold_pct": -0.1,
            "entry_trailing_double_down_factor": 0.1,
            "close_grid_markup_start": 0.01,
            "close_grid_markup_end": 0.01,
            "close_grid_qty_pct": 0.1,
            "close_trailing_grid_ratio": -1,
            "close_trailing_qty_pct": 0.1,
            "close_trailing_retracement_pct": 0,
            "close_trailing_threshold_pct": -0.1,
            "unstuck_close_pct": 0.005,
            "unstuck_ema_dist": -0.1,
            "unstuck_loss_allowance_pct": 0.01,
            "unstuck_threshold": 0.7,
            "enforce_exposure_limit": True,
            "filter_log_range_ema_span": 60,
            "filter_volume_drop_pct": 0,
            "filter_volume_ema_span": 10,
        },
        "short": {
            "n_positions": 0,
            "total_wallet_exposure_limit": 0,
            "ema_span_0": 200,
            "ema_span_1": 200,
            "entry_initial_qty_pct": 0.025,
            "entry_initial_ema_dist": -0.1,
            "entry_grid_spacing_pct": 0.01,
            "entry_grid_spacing_we_weight": 0,
            "entry_grid_spacing_log_weight": 0,
            "entry_grid_spacing_log_span_hours": 24,
            "entry_grid_double_down_factor": 0.1,
            "entry_trailing_grid_ratio": -1,
            "entry_trailing_retracement_pct": 0,
            "entry_trailing_threshold_pct": -0.1,
            "entry_trailing_double_down_factor": 0.1,
            "close_grid_markup_start": 0.01,
            "close_grid_markup_end": 0.01,
            "close_grid_qty_pct": 0.1,
            "close_trailing_grid_ratio": -1,
            "close_trailing_qty_pct": 0.1,
            "close_trailing_retracement_pct": 0,
            "close_trailing_threshold_pct": -0.1,
            "unstuck_close_pct": 0.005,
            "unstuck_ema_dist": -0.1,
            "unstuck_loss_allowance_pct": 0.01,
            "unstuck_threshold": 0.7,
            "enforce_exposure_limit": True,
            "filter_log_range_ema_span": 10,
            "filter_volume_drop_pct": 0,
            "filter_volume_ema_span": 10,
        },
    },
    "logging": {"level": 0},
}

ASTER_USER_INFO = {
    "exchange": "aster",
    "api_user": "0x1111111111111111111111111111111111111111",
    "api_signer": "0x2222222222222222222222222222222222222222",
    "api_private_key": "0xabc123",
}


def _make_bot() -> AsterBot:
    config = copy.deepcopy(TEST_CONFIG)
    with patch("passivbot.load_user_info", return_value=ASTER_USER_INFO), patch(
        "procedures.load_user_info", return_value=ASTER_USER_INFO
    ), patch("passivbot.load_broker_code", return_value=""), patch(
        "passivbot.resolve_custom_endpoint_override", return_value=None
    ), patch("passivbot.CandlestickManager"):
        bot = AsterBot(config)
    bot.markets_dict = translate_aster_exchange_info(SAMPLE_EXCHANGE_INFO)
    bot.set_market_specific_settings()
    bot.active_symbols = ["BTC/USDT:USDT"]
    bot.open_orders = {}
    bot.positions = {}
    bot.coin_overrides = {}
    bot.approved_coins_minus_ignored_coins = {
        "long": {"BTC/USDT:USDT", "ETH/USDT:USDT"},
        "short": set(),
    }
    return bot


def _fake_signing_dependencies():
    class FakeWeb3:
        @staticmethod
        def to_checksum_address(value):
            return value

        @staticmethod
        def keccak(value):
            return bytes.fromhex("12" * 32)

    class FakeAccount:
        @staticmethod
        def sign_message(message, private_key):
            return SimpleNamespace(signature=bytes.fromhex("34" * 65))

    def fake_encode_defunct(*, hexstr):
        return hexstr

    def fake_encode(types, values):
        return b"encoded"

    return FakeWeb3, FakeAccount, fake_encode_defunct, fake_encode


def test_aster_configuration_defaults():
    cfg = AsterConfiguration.from_user_info({"exchange": "aster"})
    assert cfg.base_url == ASTER_DEFAULT_BASE_URL
    assert cfg.ws_url == ASTER_DEFAULT_WS_URL
    assert cfg.balance_mode == "auto"


def test_sign_v3_params_nonce_is_monotonic_when_clock_repeats():
    client = AsterRestClient(
        AsterConfiguration(
            api_user=ASTER_USER_INFO["api_user"],
            api_signer=ASTER_USER_INFO["api_signer"],
            api_private_key=ASTER_USER_INFO["api_private_key"],
        )
    )
    with patch("exchanges.aster_rest._load_signing_dependencies", return_value=_fake_signing_dependencies()), patch(
        "exchanges.aster_rest.time.time", return_value=1000.0
    ):
        first = client._sign_v3_params({})
        second = client._sign_v3_params({})
    assert int(second["nonce"]) == int(first["nonce"]) + 1
    assert int(second["timestamp"]) == int(first["timestamp"]) + 1


def test_extract_error_details_tolerates_null_or_bad_codes():
    assert _extract_error_details({"code": None, "msg": "edge body"}) == (None, "edge body")
    assert _extract_error_details({"code": "", "msg": "edge body"}) == (None, "edge body")
    assert _extract_error_details({"code": "not-int", "msg": "edge body"}) == (None, "edge body")


def test_aster_rest_error_classifier_maps_rate_and_transient_errors():
    client = AsterRestClient(AsterConfiguration())
    with pytest.raises(RateLimitExceeded):
        client._raise_classified_error(
            status=429,
            code=None,
            message="too many requests",
            path="/fapi/v3/account",
            payload={},
            headers={},
            method="GET",
        )
    with pytest.raises(RateLimitExceeded):
        client._raise_classified_error(
            status=418,
            code=None,
            message="banned",
            path="/fapi/v3/account",
            payload={},
            headers={},
            method="GET",
        )
    with pytest.raises(NetworkError):
        client._raise_classified_error(
            status=503,
            code=None,
            message="unknown",
            path="/fapi/v3/account",
            payload={},
            headers={},
            method="GET",
        )
    with pytest.raises(AsterExecutionStatusUnknown):
        client._raise_classified_error(
            status=503,
            code=None,
            message="unknown",
            path="/fapi/v3/order",
            payload={},
            headers={},
            method="POST",
        )


@pytest.mark.asyncio
async def test_request_json_with_fallback_does_not_hide_rate_limit(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = 0

    async def fake_request_json(method, path, **kwargs):
        nonlocal calls
        calls += 1
        raise RateLimitExceeded("rate limited")

    monkeypatch.setattr(client, "_request_json", fake_request_json)
    with pytest.raises(RateLimitExceeded):
        await client._request_json_with_fallback("GET", ("/a", "/b"))

    assert calls == 1


@pytest.mark.asyncio
async def test_request_json_with_fallback_does_not_hide_unknown_execution(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = 0

    async def fake_request_json(method, path, **kwargs):
        nonlocal calls
        calls += 1
        raise AsterExecutionStatusUnknown("execution status unknown")

    monkeypatch.setattr(client, "_request_json", fake_request_json)
    with pytest.raises(AsterExecutionStatusUnknown):
        await client._request_json_with_fallback("POST", ("/fapi/v3/order", "/fallback"))

    assert calls == 1


@pytest.mark.asyncio
async def test_request_json_wraps_transport_timeout(monkeypatch):
    client = AsterRestClient(AsterConfiguration())

    class TimeoutSession:
        def request(self, *args, **kwargs):
            raise asyncio.TimeoutError("slow edge")

    monkeypatch.setattr(client, "ensure_session", AsyncMock(return_value=TimeoutSession()))

    with pytest.raises(NetworkError, match="Aster network error"):
        await client._request_json("GET", "/fapi/v3/account")


@pytest.mark.asyncio
async def test_private_request_json_serializes_signed_private_requests():
    client = AsterRestClient(
        AsterConfiguration(
            api_user=ASTER_USER_INFO["api_user"],
            api_signer=ASTER_USER_INFO["api_signer"],
            api_private_key=ASTER_USER_INFO["api_private_key"],
        )
    )
    active = 0
    max_active = 0
    seen_nonces = []

    async def fake_request_json_with_fallback(method, paths, *, params=None, data=None, headers=None):
        nonlocal active, max_active
        payload = params if params is not None else data
        seen_nonces.append(int(payload["nonce"]))
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"code": 200}

    with patch("exchanges.aster_rest._load_signing_dependencies", return_value=_fake_signing_dependencies()), patch.object(
        client, "_request_json_with_fallback", side_effect=fake_request_json_with_fallback
    ):
        await asyncio.gather(
            client._private_request_json("GET", ("/fapi/v3/account",)),
            client._private_request_json("GET", ("/fapi/v3/positionRisk",)),
        )

    assert max_active == 1
    assert len(seen_nonces) == 2
    assert seen_nonces[1] > seen_nonces[0]


def test_websocket_config_defaults_follow_credentials():
    cfg = AsterWebsocketConfig.from_credentials(
        AsterConfiguration.from_user_info({"exchange": "aster"})
    )
    assert cfg.private_stream_mode == "v3"
    assert cfg.private_stale_seconds == 180.0


def test_websocket_backoff_delay_exponentially_grows_and_caps(monkeypatch):
    monkeypatch.setattr("exchanges.aster_ws.random.uniform", lambda a, b: 0.0)
    assert _exponential_backoff_delay(0, base=1.0, cap=60.0, jitter_fraction=0.25) == 1.0
    assert _exponential_backoff_delay(1, base=1.0, cap=60.0, jitter_fraction=0.25) == 2.0
    assert _exponential_backoff_delay(2, base=1.0, cap=60.0, jitter_fraction=0.25) == 4.0
    assert _exponential_backoff_delay(8, base=1.0, cap=60.0, jitter_fraction=0.25) == 60.0


def test_translate_exchange_info_normalizes_symbols_and_filters():
    markets = translate_aster_exchange_info(SAMPLE_EXCHANGE_INFO)
    btc = markets["BTC/USDT:USDT"]
    assert btc["id"] == "BTCUSDT"
    assert btc["precision"]["price"] == 0.1
    assert btc["precision"]["amount"] == 0.001
    assert btc["limits"]["amount"]["min"] == 0.001
    assert btc["limits"]["cost"]["min"] == 5.0
    assert btc["maker"] == 0.0
    assert btc["taker"] == 0.0004
    assert "maxLeverage" not in btc["info"]


@pytest.mark.asyncio
async def test_load_markets_aster_uses_custom_loader_and_builds_symbol_maps(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with patch(
        "exchanges.aster_rest.AsterRestClient.fetch_exchange_info",
        new=AsyncMock(return_value=SAMPLE_EXCHANGE_INFO),
    ):
        markets = await load_markets("aster", max_age_ms=0, verbose=False)
    assert "BTC/USDT:USDT" in markets
    assert os.path.exists(tmp_path / "caches" / "aster" / "markets.json")
    assert os.path.exists(tmp_path / "caches" / "aster" / "coin_to_symbol_map.json")
    assert os.path.exists(tmp_path / "caches" / "symbol_to_coin_map.json")
    with open(tmp_path / "caches" / "aster" / "markets.json", "r") as f:
        cached = json.load(f)
    assert "BTC/USDT:USDT" in cached


def test_get_quote_aster_defaults_to_usdt():
    assert get_quote("aster") == "USDT"


@pytest.mark.asyncio
async def test_fetch_balance_single_asset_uses_cross_wallet_excluding_upnl():
    bot = _make_bot()
    bot._aster_multi_assets_mode = False
    # totalMarginBalance (91.25) = wallet + uPnL and availableBalance (123.45) is margin-reduced;
    # balance must be the wallet figure (totalCrossWalletBalance) so it excludes uPnL.
    bot.cca.fetch_account = AsyncMock(
        return_value={
            "totalMarginBalance": "91.25",
            "totalCrossWalletBalance": "88.8",
            "availableBalance": "123.45",
            "assets": [{"asset": "USDT", "availableBalance": "90.0", "crossWalletBalance": "88.8", "marginBalance": "91.25", "marginAvailable": True}],
        }
    )
    assert await bot.fetch_balance() == 88.8


def test_extract_account_balance_asset_row_prefers_wallet_zero_cross_fallback():
    bot = _make_bot()
    account = {
        "assets": [
            {
                "asset": "USDT",
                "crossWalletBalance": "0",
                "walletBalance": "42",
                "marginAvailable": True,
            }
        ]
    }
    assert bot._extract_account_collateral_balance(account, multi_assets_mode=False) == 42.0


@pytest.mark.asyncio
async def test_fetch_balance_multi_asset_sums_wallet_balances_of_margin_stables():
    bot = _make_bot()
    bot._aster_multi_assets_mode = True
    # Sum cross/wallet balances of margin-available stables only (USDF excluded; BNB not a stable),
    # using wallet figures so uPnL (in marginBalance) is not counted: 10 + 5 = 15.0.
    bot.cca.fetch_account = AsyncMock(
        return_value={
            "availableBalance": "99.4",
            "assets": [
                {"asset": "USDT", "availableBalance": "99.4", "walletBalance": "10", "crossWalletBalance": "10", "marginBalance": "11.5", "marginAvailable": True},
                {"asset": "USDC", "availableBalance": "99.5", "walletBalance": "5", "crossWalletBalance": "5", "marginBalance": "5.75", "marginAvailable": True},
                {"asset": "USDF", "availableBalance": "99.4", "walletBalance": "7", "crossWalletBalance": "7", "marginBalance": "7.1", "marginAvailable": False},
                {"asset": "BNB", "availableBalance": "99", "walletBalance": "99", "crossWalletBalance": "99", "marginBalance": "99", "marginAvailable": True},
            ]
        }
    )
    assert await bot.fetch_balance() == 15.0


def test_extract_ws_balance_total_multi_asset_sums_wallet_balances_excluding_upnl():
    bot = _make_bot()
    bot._aster_multi_assets_mode = True
    # The position uPnL (0.93171179) must be ignored: balance is wallet balance only.
    total = bot._extract_ws_balance_total(
        [
            {"a": "USDT", "wb": "17.60042047"},
            {"a": "USDC", "wb": "99.00681264"},
            {"a": "USDF", "wb": "0.09105510"},
        ],
        [{"up": "0.93171179"}],
    )
    assert total == pytest.approx(116.69828821)


def test_extract_ws_balance_total_skips_non_margin_available_stable():
    bot = _make_bot()
    bot._aster_multi_assets_mode = True
    total = bot._extract_ws_balance_total(
        [
            {"a": "USDT", "wb": "10", "marginAvailable": False},
            {"a": "USDC", "wb": "5", "marginAvailable": True},
        ],
        [],
    )
    assert total == pytest.approx(5.0)


def test_translate_exchange_info_treats_usd1_as_linear_stable():
    info = copy.deepcopy(SAMPLE_EXCHANGE_INFO)
    usd1_symbol = copy.deepcopy(info["symbols"][0])
    usd1_symbol.update(
        {
            "symbol": "BTCUSD1",
            "quoteAsset": "USD1",
            "marginAsset": "USD1",
        }
    )
    info["symbols"] = [usd1_symbol]
    markets = translate_aster_exchange_info(info)
    market = markets["BTC/USD1:USD1"]
    assert market["linear"] is True
    assert market["maker"] == 0.0
    assert market["taker"] == 0.00005


def test_translate_exchange_info_keeps_explicit_aster_fee_fields():
    info = copy.deepcopy(SAMPLE_EXCHANGE_INFO)
    info["symbols"][0]["makerCommissionRate"] = "0.0001"
    info["symbols"][0]["takerCommissionRate"] = "0.0003"
    markets = translate_aster_exchange_info(info)
    market = markets["BTC/USDT:USDT"]
    assert market["maker"] == 0.0001
    assert market["taker"] == 0.0003


@pytest.mark.asyncio
async def test_fetch_positions_parses_one_way_long_and_short():
    bot = _make_bot()
    bot.cca.fetch_position_risk = AsyncMock(
        return_value=[
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0.5", "entryPrice": "70000"},
            {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "-1.25", "entryPrice": "3500"},
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0", "entryPrice": "0"},
        ]
    )
    positions = await bot.fetch_positions()
    assert positions == [
        {"symbol": "BTC/USDT:USDT", "position_side": "long", "size": 0.5, "price": 70000.0},
        {"symbol": "ETH/USDT:USDT", "position_side": "short", "size": 1.25, "price": 3500.0},
    ]


@pytest.mark.asyncio
async def test_fetch_open_orders_normalizes_one_way_reduce_only():
    bot = _make_bot()
    bot.cca.fetch_open_orders = AsyncMock(
        return_value=[
            {
                "symbol": "BTCUSDT",
                "orderId": 123,
                "clientOrderId": "cid-1",
                "side": "SELL",
                "positionSide": "BOTH",
                "reduceOnly": True,
                "origQty": "0.25",
                "price": "71000",
                "status": "NEW",
                "time": 1710001000000,
            }
        ]
    )
    orders = await bot.fetch_open_orders()
    assert orders[0]["id"] == "123"
    assert orders[0]["symbol"] == "BTC/USDT:USDT"
    assert orders[0]["position_side"] == "long"
    assert orders[0]["reduceOnly"] is True


def test_get_order_execution_params_maps_one_way_orders_to_both():
    bot = _make_bot()
    params = bot.get_order_execution_params(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "sell",
            "position_side": "long",
            "reduce_only": True,
            "type": "limit",
            "custom_id": "abcdef",
        }
    )
    assert params["positionSide"] == "BOTH"
    assert params["reduceOnly"] is True
    assert params["timeInForce"] == "GTC"
    assert params["newClientOrderId"] == "abcdef"


@pytest.mark.asyncio
async def test_execute_order_uses_post_only_gtx_and_normalizes_response():
    bot = _make_bot()
    bot.config["live"]["time_in_force"] = "post_only"
    bot.cca.create_order = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 987,
            "clientOrderId": "cid-987",
            "side": "BUY",
            "positionSide": "BOTH",
            "origQty": "0.01",
            "price": "70000",
            "status": "NEW",
            "time": 1710002000000,
        }
    )
    result = await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.01,
            "price": 70000.0,
            "type": "limit",
            "reduce_only": False,
            "custom_id": "cid-987",
        }
    )
    assert bot.cca.create_order.await_args.kwargs["params"]["timeInForce"] == "GTX"
    assert bot.cca.create_order.await_args.kwargs["params"]["positionSide"] == "BOTH"
    assert result["id"] == "987"
    assert result["symbol"] == "BTC/USDT:USDT"


@pytest.mark.asyncio
async def test_execute_order_quantizes_price_and_qty_before_submit():
    bot = _make_bot()
    bot.config["live"]["time_in_force"] = "post_only"
    bot.cca.create_order = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 988,
            "clientOrderId": "cid-988",
            "side": "BUY",
            "positionSide": "BOTH",
            "origQty": "0.123",
            "price": "70000.1",
            "status": "NEW",
            "time": 1710002000001,
        }
    )
    await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.1230000004,
            "price": 70000.1000000001,
            "type": "limit",
            "reduce_only": False,
            "custom_id": "cid-988",
        }
    )
    call_kwargs = bot.cca.create_order.await_args.kwargs
    assert call_kwargs["amount"] == pytest.approx(0.123)
    assert call_kwargs["price"] == pytest.approx(70000.1)
    assert call_kwargs["params"]["timeInForce"] == "GTX"


def test_did_create_order_returns_false_for_exception_objects():
    bot = _make_bot()
    assert bot.did_create_order(AsterAPIError("boom")) is False


@pytest.mark.asyncio
async def test_execute_order_defers_rate_limit_without_exception():
    bot = _make_bot()
    bot.cca.create_order = AsyncMock(side_effect=RateLimitExceeded("rate limited"))
    result = await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.01,
            "price": 70000.0,
            "type": "limit",
            "reduce_only": False,
        }
    )
    assert result == {}


@pytest.mark.asyncio
async def test_execute_order_recovers_unknown_503_by_client_order_id():
    bot = _make_bot()
    bot.cca.create_order = AsyncMock(side_effect=AsterExecutionStatusUnknown("unknown"))
    bot.cca.fetch_order_status = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 123,
            "clientOrderId": "0x0001abcd",
            "side": "BUY",
            "positionSide": "LONG",
            "origQty": "0.01",
            "price": "70000",
            "status": "NEW",
            "time": 1710000000000,
        }
    )

    result = await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.01,
            "price": 70000.0,
            "type": "limit",
            "reduce_only": False,
            "custom_id": "0x0001abcd",
        }
    )

    assert result["id"] == "123"
    bot.cca.fetch_order_status.assert_awaited_once_with(
        "BTC/USDT:USDT",
        client_order_id="0x0001abcd",
    )


@pytest.mark.asyncio
async def test_execute_cancellation_recovers_unknown_503_by_order_id():
    bot = _make_bot()
    bot.cca.cancel_order = AsyncMock(side_effect=AsterExecutionStatusUnknown("unknown"))
    bot.cca.fetch_order_status = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 123,
            "clientOrderId": "0x0001abcd",
            "side": "BUY",
            "positionSide": "LONG",
            "origQty": "0.01",
            "price": "70000",
            "status": "CANCELED",
            "time": 1710000000000,
        }
    )

    result = await bot.execute_cancellation(
        {"symbol": "BTC/USDT:USDT", "id": "123", "clientOrderId": "0x0001abcd"}
    )

    assert result["id"] == "123"
    bot.cca.fetch_order_status.assert_awaited_once_with(
        "BTC/USDT:USDT",
        order_id=123,
        client_order_id="0x0001abcd",
    )


@pytest.mark.asyncio
async def test_fetch_user_trades_range_chunks_long_lookback(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = []

    async def fake_fetch_user_trades(symbol, start_time=None, end_time=None, from_id=None, limit=None):
        calls.append(
            {
                "symbol": symbol,
                "start_time": start_time,
                "end_time": end_time,
                "from_id": from_id,
                "limit": limit,
            }
        )
        return [{"symbol": "BTCUSDT", "id": len(calls), "time": end_time}]

    monkeypatch.setattr(client, "fetch_user_trades", fake_fetch_user_trades)
    end_time = 30 * 24 * 60 * 60 * 1000
    trades = await client.fetch_user_trades_range(
        "BTC/USDT:USDT",
        start_time=0,
        end_time=end_time,
    )

    assert len(calls) >= 5
    assert all(call["end_time"] - call["start_time"] <= ASTER_USER_TRADES_WINDOW_MS for call in calls)
    assert all(call["from_id"] is None for call in calls)
    assert [trade["id"] for trade in trades] == list(range(1, len(calls) + 1))


@pytest.mark.asyncio
async def test_fetch_user_trades_range_defaults_end_time_to_exchange_time(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = []
    monkeypatch.setattr(client, "fetch_time", AsyncMock(return_value=1710000000000))

    async def fake_fetch_user_trades(symbol, start_time=None, end_time=None, from_id=None, limit=None):
        calls.append((start_time, end_time))
        return []

    monkeypatch.setattr(client, "fetch_user_trades", fake_fetch_user_trades)
    await client.fetch_user_trades_range("BTC/USDT:USDT", start_time=1709990000000)

    assert calls == [(1709990000000, 1710000000000)]


@pytest.mark.asyncio
async def test_fetch_user_trades_range_paginates_full_time_window(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = []
    start_time = 1710000000000

    async def fake_fetch_user_trades(symbol, start_time=None, end_time=None, from_id=None, limit=None):
        calls.append((start_time, end_time, from_id, limit))
        if len(calls) == 1:
            return [
                {"symbol": "BTCUSDT", "id": idx, "time": start_time + idx}
                for idx in range(1000)
            ]
        return []

    monkeypatch.setattr(client, "fetch_user_trades", fake_fetch_user_trades)
    trades = await client.fetch_user_trades_range(
        "BTC/USDT:USDT",
        start_time=start_time,
        end_time=start_time + 10_000,
    )

    assert len(trades) == 1000
    assert calls[0] == (start_time, start_time + 10_000, None, 1000)
    assert calls[1][0] == start_time + 1000


@pytest.mark.asyncio
async def test_fetch_user_trades_range_deduplicates_overlapping_windows(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = 0
    start_time = 1710000000000

    async def fake_fetch_user_trades(symbol, start_time=None, end_time=None, from_id=None, limit=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [
                {"symbol": "BTCUSDT", "id": 1, "time": start_time},
                {"symbol": "BTCUSDT", "id": 2, "time": start_time + 1},
            ]
        return [{"symbol": "BTCUSDT", "id": 2, "time": start_time + 1}]

    monkeypatch.setattr(client, "fetch_user_trades", fake_fetch_user_trades)
    trades = await client.fetch_user_trades_range(
        "BTC/USDT:USDT",
        start_time=start_time,
        end_time=start_time + ASTER_USER_TRADES_WINDOW_MS + 10,
    )

    assert [trade["id"] for trade in trades] == [1, 2]


@pytest.mark.asyncio
async def test_fetch_user_trades_range_logs_same_timestamp_overflow(monkeypatch, caplog):
    client = AsterRestClient(AsterConfiguration())
    start_time = 1710000000000

    async def fake_fetch_user_trades(symbol, start_time=None, end_time=None, from_id=None, limit=None):
        if from_id is not None:
            return []
        return [
            {"symbol": "BTCUSDT", "id": idx, "time": start_time}
            for idx in range(1000)
        ]

    monkeypatch.setattr(client, "fetch_user_trades", fake_fetch_user_trades)
    caplog.set_level("WARNING")
    trades = await client.fetch_user_trades_range(
        "BTC/USDT:USDT",
        start_time=start_time,
        end_time=start_time + 10_000,
    )

    assert len(trades) == 1000
    assert "same-timestamp page" in caplog.text


@pytest.mark.asyncio
async def test_fetch_all_orders_range_chunks_long_lookback_and_deduplicates(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    calls = []

    async def fake_fetch_all_orders(
        symbol,
        start_time=None,
        end_time=None,
        limit=None,
        order_id=None,
    ):
        calls.append(
            {
                "symbol": symbol,
                "start_time": start_time,
                "end_time": end_time,
                "limit": limit,
                "order_id": order_id,
            }
        )
        return [
            {"symbol": "BTCUSDT", "orderId": 1, "time": start_time},
            {"symbol": "BTCUSDT", "orderId": len(calls) + 1, "time": end_time},
        ]

    monkeypatch.setattr(client, "fetch_all_orders", fake_fetch_all_orders)
    orders = await client.fetch_all_orders_range(
        "BTC/USDT:USDT",
        start_time=0,
        end_time=(2 * ASTER_USER_TRADES_WINDOW_MS) + 1000,
    )

    assert len(calls) == 3
    assert all(call["end_time"] - call["start_time"] <= ASTER_USER_TRADES_WINDOW_MS for call in calls)
    assert all(call["order_id"] is None for call in calls)
    order_ids = [order["orderId"] for order in orders]
    assert set(order_ids) == {1, 2, 3, 4}
    assert order_ids.count(1) == 1


@pytest.mark.asyncio
async def test_fetch_pnls_fans_out_per_symbol_and_sorts():
    bot = _make_bot()
    bot.positions = {
        "ETH/USDT:USDT": {
            "long": {"size": 1.0, "price": 3000.0},
            "short": {"size": 0.0, "price": 0.0},
        }
    }
    bot.cca.fetch_user_trades = AsyncMock(
        side_effect=[
            [
                {
                    "symbol": "BTCUSDT",
                    "id": 1,
                    "time": 1710003000000,
                    "side": "BUY",
                    "positionSide": "BOTH",
                    "qty": "0.01",
                    "price": "70000",
                    "realizedPnl": "0",
                    "commission": "0.1",
                }
            ],
            [
                {
                    "symbol": "ETHUSDT",
                    "id": 2,
                    "time": 1710002000000,
                    "side": "SELL",
                    "positionSide": "SHORT",
                    "qty": "0.2",
                    "price": "3500",
                    "realizedPnl": "12.5",
                    "commission": "0.2",
                }
            ],
        ]
    )
    pnls = await bot.fetch_pnls()
    assert [x["symbol"] for x in pnls] == ["ETH/USDT:USDT", "BTC/USDT:USDT"]
    assert pnls[0]["position_side"] == "short"
    assert pnls[1]["position_side"] == "long"
    assert pnls[0]["pnl"] == 12.5


@pytest.mark.asyncio
async def test_update_exchange_config_honors_hedge_mode_and_balance_mode():
    config = copy.deepcopy(TEST_CONFIG)
    config["live"]["hedge_mode"] = True
    user_info = dict(ASTER_USER_INFO)
    user_info["balance_mode"] = "multi_asset_stables"
    with patch("passivbot.load_user_info", return_value=user_info), patch(
        "procedures.load_user_info", return_value=user_info
    ), patch("passivbot.load_broker_code", return_value=""), patch(
        "passivbot.resolve_custom_endpoint_override", return_value=None
    ), patch("passivbot.CandlestickManager"):
        bot = AsterBot(config)
    # Account currently one-way; hedge_mode=true should switch it to dual-side.
    bot.cca.get_position_mode = AsyncMock(return_value=False)
    bot.cca.set_position_mode = AsyncMock(return_value={"code": 200})
    bot.cca.get_multi_assets_mode = AsyncMock(return_value=False)
    bot.cca.set_multi_assets_mode = AsyncMock(return_value={"code": 200})
    await bot.update_exchange_config()
    bot.cca.set_position_mode.assert_awaited_once_with(True)
    bot.cca.set_multi_assets_mode.assert_awaited_once_with(True)
    assert bot._aster_dual_side_position is True


@pytest.mark.asyncio
async def test_update_exchange_config_fails_fast_when_account_mode_cannot_switch():
    # Want hedge, but the account refuses the switch (open positions); rather than send orders
    # with the wrong positionSide we must raise.
    bot = _make_bot()
    bot._config_hedge_mode = True
    bot.cca.get_position_mode = AsyncMock(return_value=False)
    bot.cca.set_position_mode = AsyncMock(
        side_effect=AsterAPIError("position exists", code=-4068)
    )
    bot.cca.get_multi_assets_mode = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError):
        await bot.update_exchange_config()


@pytest.mark.asyncio
async def test_update_exchange_config_fails_fast_when_both_sides_in_one_way():
    # One-way account but the strategy enables both long and short -> would diverge -> refuse.
    bot = _make_bot()
    bot._config_hedge_mode = False
    bot.config["bot"]["short"]["total_wallet_exposure_limit"] = 0.5
    bot.cca.get_position_mode = AsyncMock(return_value=False)
    bot.cca.set_position_mode = AsyncMock(return_value={"code": 200})
    with pytest.raises(RuntimeError):
        await bot.update_exchange_config()


@pytest.mark.asyncio
async def test_update_exchange_config_by_symbols_clamps_leverage_to_market_max():
    bot = _make_bot()
    bot.max_leverage["BTC/USDT:USDT"] = 5
    bot.cca.change_leverage = AsyncMock(return_value={"leverage": 5})
    bot.cca.set_margin_type = AsyncMock(return_value={"code": 200})
    await bot.update_exchange_config_by_symbols(["BTC/USDT:USDT"])
    bot.cca.change_leverage.assert_awaited_once_with("BTC/USDT:USDT", 5)
    bot.cca.set_margin_type.assert_awaited_once_with("BTC/USDT:USDT", "CROSSED")


@pytest.mark.asyncio
async def test_update_exchange_config_by_symbols_uses_leverage_brackets_when_market_max_missing():
    bot = _make_bot()
    bot.max_leverage["BTC/USDT:USDT"] = 0
    bot.cca.fetch_leverage_brackets = AsyncMock(
        return_value=[
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {"bracket": 1, "initialLeverage": 7},
                    {"bracket": 2, "initialLeverage": 5},
                ],
            }
        ]
    )
    bot.cca.change_leverage = AsyncMock(return_value={"leverage": 7})
    bot.cca.set_margin_type = AsyncMock(return_value={"code": 200})

    await bot.update_exchange_config_by_symbols(["BTC/USDT:USDT"])

    bot.cca.fetch_leverage_brackets.assert_awaited_once()
    bot.cca.change_leverage.assert_awaited_once_with("BTC/USDT:USDT", 7)


@pytest.mark.asyncio
async def test_update_exchange_config_by_symbols_tolerates_leverage_bracket_failure():
    bot = _make_bot()
    bot.max_leverage["BTC/USDT:USDT"] = 0
    bot.cca.fetch_leverage_brackets = AsyncMock(side_effect=RuntimeError("brackets down"))
    bot.cca.change_leverage = AsyncMock(return_value={"leverage": 10})
    bot.cca.set_margin_type = AsyncMock(return_value={"code": 200})

    await bot.update_exchange_config_by_symbols(["BTC/USDT:USDT"])

    bot.cca.change_leverage.assert_awaited_once_with("BTC/USDT:USDT", 10)


@pytest.mark.asyncio
async def test_handle_private_account_update_refreshes_ws_balance_and_positions():
    bot = _make_bot()
    bot.balance = 0.0
    bot.handle_balance_update = AsyncMock()
    await bot._handle_private_ws_message(
        {
            "e": "ACCOUNT_UPDATE",
            "E": 1710004000000,
            "a": {
                "B": [{"a": "USDT", "wb": "42.5"}],
                "P": [{"s": "BTCUSDT", "pa": "0.02", "ep": "70100", "ps": "LONG"}],
            },
        },
        "v3",
    )
    assert bot._ws_balance_cache == 42.5
    assert bot.balance == 42.5
    assert bot._ws_positions_cache == [
        {
            "symbol": "BTC/USDT:USDT",
            "position_side": "long",
            "size": 0.02,
            "price": 70100.0,
        }
    ]
    bot.handle_balance_update.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_private_account_update_merges_partial_multi_asset_balances():
    bot = _make_bot()
    bot.balance = 0.0
    bot._aster_multi_assets_mode = True
    bot._ws_balance_assets_cache = {
        "USDF": {"asset": "USDF", "wb": "116.82105510"},
        "USDT": {"asset": "USDT", "wb": "0.02067084"},
        "USDC": {"asset": "USDC", "wb": "0.00000064"},
    }
    bot.handle_balance_update = AsyncMock()
    await bot._handle_private_ws_message(
        {
            "e": "ACCOUNT_UPDATE",
            "E": 1710004000000,
            "a": {
                "B": [{"a": "USDT", "wb": "0.12785969"}],
                "P": [{"s": "BTCUSDT", "pa": "0.02", "ep": "70100", "ps": "LONG", "up": "0.26642823"}],
            },
        },
        "v3",
    )
    # uPnL (0.26642823) is intentionally excluded from balance.
    expected_balance = 116.82105510 + 0.12785969 + 0.00000064
    assert bot._ws_balance_cache == pytest.approx(expected_balance)
    assert bot.balance == pytest.approx(expected_balance)
    assert bot._ws_balance_assets_cache["USDF"]["wb"] == "116.82105510"
    assert bot._ws_balance_assets_cache["USDT"]["wb"] == "0.12785969"
    bot.handle_balance_update.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_private_order_trade_update_updates_order_cache_and_ws_fill_cache():
    bot = _make_bot()
    bot.handle_order_update = MagicMock()
    await bot._handle_private_ws_message(
        {
            "e": "ORDER_TRADE_UPDATE",
            "E": 1710005000000,
            "o": {
                "s": "BTCUSDT",
                "S": "BUY",
                "X": "PARTIALLY_FILLED",
                "x": "TRADE",
                "i": 111,
                "c": "0x0001abcd",
                "ps": "LONG",
                "R": False,
                "q": "0.03",
                "l": "0.01",
                "L": "70200",
                "rp": "1.5",
                "n": "0.02",
                "N": "USDT",
                "t": 222,
                "T": 1710005000000,
                "p": "70200",
            },
        },
        "v3",
    )
    assert bot._ws_open_orders_cache is not None
    assert bot._ws_open_orders_cache[0]["id"] == "111"
    assert "BTCUSDT:222" in bot._ws_fill_events_cache
    assert bot._ws_fill_events_cache["BTCUSDT:222"]["client_order_id"] == "0x0001abcd"
    bot.handle_order_update.assert_called_once()


def test_aster_order_detail_cache_is_bounded():
    bot = _make_bot()
    bot._aster_order_detail_cache_max = 2
    with patch("exchanges.aster.time.monotonic", side_effect=[1.0, 2.0, 3.0]):
        bot._cache_order_details("BTC/USDT:USDT", 1, "a", "entry")
        bot._cache_order_details("BTC/USDT:USDT", 2, "b", "entry")
        bot._cache_order_details("BTC/USDT:USDT", 3, "c", "entry")
    assert list(bot._aster_order_detail_cache) == [
        ("BTC/USDT:USDT", "2"),
        ("BTC/USDT:USDT", "3"),
    ]
    assert bot._get_cached_order_details("BTC/USDT:USDT", 3) == ("c", "entry", None, "")


def test_ws_order_event_times_cache_is_bounded():
    bot = _make_bot()
    bot._ws_order_event_times_max = 2
    bot._ws_order_event_times = {"a": 1, "b": 2, "c": 3}
    bot._prune_ws_order_event_times()
    assert bot._ws_order_event_times == {"b": 2, "c": 3}


def test_aster_websocket_private_stream_stale_ignores_public_clock():
    manager = AsterWebsocketManager(
        AsterWebsocketConfig(private_stale_seconds=1.0, public_stale_seconds=60.0),
        rest_client=SimpleNamespace(),
    )
    now = time.monotonic()
    manager._last_private_message_s = now - 2.0
    manager._last_public_message_s = now

    assert manager._private_stream_is_stale() is True
    assert manager._public_stream_is_stale() is False


def test_aster_websocket_public_symbol_normalization_caps_sorts_and_dedupes():
    symbols = ["ETH/USDT:USDT", "BTC/USDT:USDT", "BTC/USDT:USDT"] + [
        f"SYM{i}/USDT:USDT" for i in range(250)
    ]
    normalized = AsterWebsocketManager._normalize_public_symbols(symbols)
    expected = tuple(sorted(set(symbols))[:200])

    assert normalized == expected
    assert len(normalized) == 200


@pytest.mark.asyncio
async def test_aster_rest_client_fetch_tickers_alias(monkeypatch):
    client = AsterRestClient(AsterConfiguration())
    monkeypatch.setattr(
        client,
        "fetch_book_ticker",
        AsyncMock(return_value=[{"symbol": "BTCUSDT", "bidPrice": "70000", "askPrice": "70002"}]),
    )
    tickers = await client.fetch_tickers()
    assert tickers["BTC/USDT:USDT"]["bid"] == 70000.0
    assert tickers["BTC/USDT:USDT"]["ask"] == 70002.0


@pytest.mark.asyncio
async def test_private_order_updates_do_not_drop_different_order_with_lower_event_time():
    bot = _make_bot()
    bot.handle_order_update = MagicMock()
    first = {
        "e": "ORDER_TRADE_UPDATE",
        "E": 1710005000000,
        "o": {
            "s": "BTCUSDT",
            "S": "BUY",
            "X": "NEW",
            "i": 111,
            "c": "0x0001aaaa",
            "ps": "LONG",
            "R": False,
            "q": "0.03",
            "p": "70200",
            "T": 1710005000000,
        },
    }
    second = copy.deepcopy(first)
    second["E"] = 1710004999000
    second["o"]["i"] = 222
    second["o"]["c"] = "0x0001bbbb"
    second["o"]["T"] = 1710004999000

    await bot._handle_private_ws_message(first, "v3")
    await bot._handle_private_ws_message(second, "v3")

    assert {order["id"] for order in bot._ws_open_orders_cache} == {"111", "222"}
    assert bot.handle_order_update.call_count == 2


@pytest.mark.asyncio
async def test_private_order_updates_are_symbol_scoped_for_same_order_id():
    bot = _make_bot()
    bot.handle_order_update = MagicMock()
    first = {
        "e": "ORDER_TRADE_UPDATE",
        "E": 1710005000000,
        "o": {
            "s": "BTCUSDT",
            "S": "BUY",
            "X": "NEW",
            "i": 111,
            "c": "0x0001aaaa",
            "ps": "LONG",
            "R": False,
            "q": "0.03",
            "p": "70200",
            "T": 1710005000000,
        },
    }
    second = copy.deepcopy(first)
    second["E"] = 1710004999000
    second["o"]["s"] = "ETHUSDT"
    second["o"]["c"] = "0x0001bbbb"
    second["o"]["q"] = "0.50"
    second["o"]["p"] = "3500"
    second["o"]["T"] = 1710004999000

    await bot._handle_private_ws_message(first, "v3")
    await bot._handle_private_ws_message(second, "v3")

    assert {
        (order["symbol"], order["id"]) for order in bot._ws_open_orders_cache
    } == {
        ("BTC/USDT:USDT", "111"),
        ("ETH/USDT:USDT", "111"),
    }
    assert bot.handle_order_update.call_count == 2


@pytest.mark.asyncio
async def test_private_order_update_still_ignores_older_event_for_same_order():
    bot = _make_bot()
    bot.handle_order_update = MagicMock()
    newer = {
        "e": "ORDER_TRADE_UPDATE",
        "E": 1710005000000,
        "o": {
            "s": "BTCUSDT",
            "S": "BUY",
            "X": "NEW",
            "i": 111,
            "c": "0x0001aaaa",
            "ps": "LONG",
            "R": False,
            "q": "0.03",
            "p": "70200",
            "T": 1710005000000,
        },
    }
    older = copy.deepcopy(newer)
    older["E"] = 1710004999000
    older["o"]["q"] = "0.05"
    older["o"]["T"] = 1710004999000

    await bot._handle_private_ws_message(newer, "v3")
    await bot._handle_private_ws_message(older, "v3")

    assert bot._ws_open_orders_cache[0]["qty"] == 0.03
    assert bot.handle_order_update.call_count == 1


@pytest.mark.asyncio
async def test_private_account_update_lower_event_time_still_applies_balance_delta():
    bot = _make_bot()
    bot.balance = 0.0
    bot.handle_balance_update = AsyncMock()
    await bot._handle_private_ws_message(
        {"e": "ACCOUNT_UPDATE", "E": 1710005000000, "a": {"B": [{"a": "USDT", "wb": "100"}], "P": []}},
        "v3",
    )
    await bot._handle_private_ws_message(
        {"e": "ACCOUNT_UPDATE", "E": 1710004999000, "a": {"B": [{"a": "USDT", "wb": "90"}], "P": []}},
        "v3",
    )

    assert bot.balance == 90.0
    assert bot.handle_balance_update.call_count == 2


@pytest.mark.asyncio
async def test_handle_public_ws_message_updates_ticker_cache_and_fetch_tickers_uses_it():
    bot = _make_bot()
    await bot._handle_public_ws_message(
        {"s": "BTCUSDT", "b": "70000.1", "a": "70000.5", "E": 1710006000000},
        "btcusdt@bookTicker",
    )
    bot.cca.fetch_book_ticker = AsyncMock(side_effect=AssertionError("REST should not be used"))
    tickers = await bot.fetch_tickers()
    assert tickers["BTC/USDT:USDT"]["bid"] == 70000.1
    assert tickers["BTC/USDT:USDT"]["ask"] == 70000.5
    assert bot._ws_public_last_message_ms > 0
    assert bot._ws_private_last_message_ms == 0


@pytest.mark.asyncio
async def test_fetch_fill_events_merges_rest_trades_and_ws_fill_cache():
    bot = _make_bot()
    bot.active_symbols = ["BTC/USDT:USDT"]
    bot.approved_coins_minus_ignored_coins = {"long": {"BTC/USDT:USDT"}, "short": set()}
    bot._ws_fill_events_cache = {
        "BTCUSDT:99": {
            "id": "BTCUSDT:99",
            "timestamp": 1710006500000,
            "datetime": "2024-03-09T00:00:00+00:00",
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "qty": 0.01,
            "price": 70300.0,
            "pnl": 0.0,
            "fees": {"currency": "USDT", "cost": 0.01},
            "pb_order_type": "unknown",
            "position_side": "long",
            "client_order_id": "",
            "raw": [{"source": "ws", "data": {}}],
        }
    }
    bot.cca.fetch_user_trades = AsyncMock(
        return_value=[
            {
                "symbol": "BTCUSDT",
                "id": 1,
                "orderId": 555,
                "time": 1710006400000,
                "side": "SELL",
                "positionSide": "LONG",
                "qty": "0.02",
                "price": "70400",
                "realizedPnl": "2.5",
                "commission": "0.03",
                "commissionAsset": "USDT",
            }
        ]
    )
    bot.cca.fetch_all_orders = AsyncMock(
        return_value=[{"clientOrderId": "0x0002beef", "orderId": 555}]
    )
    events = await bot.fetch_fill_events()
    assert [x["id"] for x in events] == ["BTCUSDT:1", "BTCUSDT:99"]
    assert events[0]["client_order_id"] == "0x0002beef"
    assert events[0]["pb_order_type"] == "entry_trailing_normal_long"


def test_build_fetcher_for_bot_supports_aster():
    bot = _make_bot()
    fetcher = _build_fetcher_for_bot(bot, ["BTC/USDT:USDT"])
    assert fetcher.__class__.__name__ == "AsterFetcher"


def test_validate_order_allows_reduce_only_below_min_notional():
    bot = _make_bot()
    # BTC MIN_NOTIONAL is 5; this order's notional is 0.001 * 1000 = 1.0 < 5.
    base = {"symbol": "BTC/USDT:USDT", "qty": 0.001, "price": 1000.0, "type": "limit"}
    assert bot._validate_order({**base, "reduce_only": True}) is None
    assert bot._validate_order({**base, "reduce_only": False}) is not None
    dust = {"symbol": "BTC/USDT:USDT", "qty": 0.0001, "price": 70000.0, "type": "limit"}
    assert bot._validate_order({**dust, "reduce_only": True}) is None
    assert bot._validate_order({**dust, "reduce_only": False}) is not None


def test_infer_position_side_open_vs_close_one_way():
    f = AsterBot._infer_position_side
    # opens (no reduceOnly, zero realized pnl)
    assert f("buy", position_side_hint="BOTH", realized_pnl=0.0) == "long"
    assert f("sell", position_side_hint="BOTH", realized_pnl=0.0) == "short"
    # closes detected via realized pnl
    assert f("sell", position_side_hint="BOTH", realized_pnl=12.5) == "long"
    assert f("buy", position_side_hint="BOTH", realized_pnl=-3.0) == "short"
    # break-even close still detected via reduceOnly
    assert f("sell", reduce_only=True, realized_pnl=0.0) == "long"
    # an explicit hedge-mode hint always wins
    assert f("buy", position_side_hint="SHORT", realized_pnl=0.0) == "short"


def test_ws_and_rest_fill_position_side_agree_on_close():
    bot = _make_bot()
    # REST userTrades-style closing sell (realized pnl != 0)
    rest_side = bot._normalize_trade_position_side(
        {"symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH", "realizedPnl": "5"},
        5.0,
    )
    # WS ORDER_TRADE_UPDATE closing sell (reduce-only + realized pnl)
    ws_event = bot._build_fill_event_from_ws_order(
        {
            "s": "BTCUSDT", "S": "SELL", "ps": "BOTH", "R": True, "rp": "5",
            "t": 7, "l": "0.01", "L": "70000", "i": 1, "c": "",
        },
        1710008000000,
    )
    assert rest_side == "long"
    assert ws_event["position_side"] == "long"


@pytest.mark.asyncio
async def test_fetch_pnls_enriches_break_even_reduce_only_close():
    bot = _make_bot()
    bot.active_symbols = ["BTC/USDT:USDT"]
    bot.approved_coins_minus_ignored_coins = {"long": {"BTC/USDT:USDT"}, "short": set()}
    bot.cca.fetch_user_trades = AsyncMock(
        return_value=[
            {
                "symbol": "BTCUSDT",
                "id": 1,
                "orderId": 555,
                "time": 1710006400000,
                "side": "SELL",
                "positionSide": "BOTH",
                "qty": "0.02",
                "price": "70400",
                "realizedPnl": "0",
                "commission": "0.03",
            }
        ]
    )
    bot.cca.fetch_all_orders = AsyncMock(
        return_value=[{"clientOrderId": "0x0002beef", "orderId": 555, "reduceOnly": True}]
    )

    pnls = await bot.fetch_pnls()

    assert pnls[0]["position_side"] == "long"
    bot.cca.fetch_all_orders.assert_awaited_once()


@pytest.mark.asyncio
async def test_account_update_merges_positions_without_dropping_other_symbols():
    bot = _make_bot()
    bot.balance = 100.0
    bot._set_ws_positions_cache(
        [
            {"symbol": "BTC/USDT:USDT", "position_side": "long", "size": 0.5, "price": 70000.0},
            {"symbol": "ETH/USDT:USDT", "position_side": "long", "size": 2.0, "price": 3500.0},
        ]
    )
    bot.handle_balance_update = AsyncMock()
    # ACCOUNT_UPDATE only carries the changed symbol (ETH); BTC must survive in the cache.
    await bot._handle_private_ws_message(
        {
            "e": "ACCOUNT_UPDATE",
            "E": 1710007000000,
            "a": {"B": [], "P": [{"s": "ETHUSDT", "pa": "3.0", "ep": "3400", "ps": "LONG"}]},
        },
        "v3",
    )
    by_key = {(p["symbol"], p["position_side"]): p for p in bot._ws_positions_cache}
    assert by_key[("BTC/USDT:USDT", "long")]["size"] == 0.5  # untouched
    assert by_key[("ETH/USDT:USDT", "long")]["size"] == 3.0  # updated, not duplicated


@pytest.mark.asyncio
async def test_fetch_positions_periodically_reconciles_even_with_fresh_ws_cache():
    bot = _make_bot()
    bot._aster_multi_assets_mode = False
    bot.balance = 100.0
    bot.handle_balance_update = AsyncMock()
    bot._private_reconcile_interval_s = 0.0
    bot._set_ws_positions_cache(
        [{"symbol": "BTC/USDT:USDT", "position_side": "long", "size": 0.5, "price": 70000.0}]
    )
    bot.cca.fetch_account = AsyncMock(
        return_value={
            "totalCrossWalletBalance": "100",
            "assets": [{"asset": "USDT", "walletBalance": "100", "marginAvailable": True}],
        }
    )
    bot.cca.fetch_position_risk = AsyncMock(return_value=[])
    bot.cca.fetch_open_orders = AsyncMock(return_value=[])

    positions = await bot.fetch_positions()

    assert positions == []
    assert bot._ws_positions_cache == []
    bot.cca.fetch_account.assert_awaited_once()
    bot.cca.fetch_position_risk.assert_awaited_once()


def test_get_order_execution_params_hedge_mode_uses_position_side():
    bot = _make_bot()
    bot._config_hedge_mode = True  # effective hedge = config AND capability(True)
    params = bot.get_order_execution_params(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "sell",
            "position_side": "long",
            "reduce_only": True,
            "type": "limit",
            "custom_id": "abcdef",
        }
    )
    assert params["positionSide"] == "LONG"
    # reduceOnly must be omitted in hedge mode (Aster/Binance reject it there)
    assert "reduceOnly" not in params


@pytest.mark.asyncio
async def test_execute_order_rounds_qty_down_and_rejects_zero():
    bot = _make_bot()
    bot.cca.create_order = AsyncMock(return_value={})
    result = await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.0004,
            "price": 70000.0,
            "type": "limit",
            "reduce_only": False,
            "custom_id": "cid-rnd-0",
        }
    )
    assert result == {}
    bot.cca.create_order.assert_not_called()


@pytest.mark.asyncio
async def test_execute_order_buy_price_rounds_down():
    bot = _make_bot()
    bot.cca.create_order = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 100,
            "clientOrderId": "cid-rnd-1",
            "side": "BUY",
            "positionSide": "BOTH",
            "origQty": "0.001",
            "price": "70000.1",
            "status": "NEW",
            "time": 1710002000001,
        }
    )
    await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.001,
            "price": 70000.15,
            "type": "limit",
            "reduce_only": False,
            "custom_id": "cid-rnd-1",
        }
    )
    call_kwargs = bot.cca.create_order.await_args.kwargs
    assert call_kwargs["price"] == pytest.approx(70000.1)


@pytest.mark.asyncio
async def test_execute_order_sell_price_rounds_up():
    bot = _make_bot()
    bot.cca.create_order = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 101,
            "clientOrderId": "cid-rnd-2",
            "side": "SELL",
            "positionSide": "BOTH",
            "origQty": "0.001",
            "price": "70000.2",
            "status": "NEW",
            "time": 1710002000001,
        }
    )
    await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "sell",
            "position_side": "long",
            "qty": 0.001,
            "price": 70000.15,
            "type": "limit",
            "reduce_only": True,
            "custom_id": "cid-rnd-2",
        }
    )
    call_kwargs = bot.cca.create_order.await_args.kwargs
    assert call_kwargs["price"] == pytest.approx(70000.2)


@pytest.mark.asyncio
async def test_execute_order_qty_truncates_not_rounds_up():
    bot = _make_bot()
    bot.cca.create_order = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": 102,
            "clientOrderId": "cid-rnd-3",
            "side": "BUY",
            "positionSide": "BOTH",
            "origQty": "0.009",
            "price": "70000.0",
            "status": "NEW",
            "time": 1710002000001,
        }
    )
    await bot.execute_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "position_side": "long",
            "qty": 0.0099999,
            "price": 70000.0,
            "type": "limit",
            "reduce_only": False,
            "custom_id": "cid-rnd-3",
        }
    )
    call_kwargs = bot.cca.create_order.await_args.kwargs
    assert call_kwargs["amount"] == pytest.approx(0.009)


@pytest.mark.asyncio
async def test_update_exchange_config_by_symbols_sleeps_between_symbols(monkeypatch):
    bot = _make_bot()
    bot.max_leverage["BTC/USDT:USDT"] = 5
    bot.max_leverage["ETH/USDT:USDT"] = 5
    bot.cca.change_leverage = AsyncMock(return_value={"leverage": 5})
    bot.cca.set_margin_type = AsyncMock(return_value={"code": 200})
    sleep_durations: list[float] = []
    real_sleep = asyncio.sleep

    async def tracking_sleep(duration):
        sleep_durations.append(duration)
        await real_sleep(0)

    monkeypatch.setattr("exchanges.aster.asyncio.sleep", tracking_sleep)
    await bot.update_exchange_config_by_symbols(["BTC/USDT:USDT", "ETH/USDT:USDT"])
    assert any(d >= 0.2 for d in sleep_durations)


@pytest.mark.asyncio
async def test_update_exchange_config_by_symbols_treats_code_4046_as_already_set(caplog):
    import logging as _logging

    bot = _make_bot()
    bot.max_leverage["BTC/USDT:USDT"] = 5
    bot.cca.change_leverage = AsyncMock(return_value={"leverage": 5})
    bot.cca.set_margin_type = AsyncMock(
        side_effect=AsterAPIError("margin type unchanged", status=400, code=-4046)
    )
    with caplog.at_level(_logging.INFO):
        await bot.update_exchange_config_by_symbols(["BTC/USDT:USDT"])
    assert any("already set" in rec.message.lower() for rec in caplog.records)
    assert not any("error setting cross margin" in rec.message.lower() for rec in caplog.records)


def test_next_timestamp_ms_is_strictly_monotonic_when_wall_clock_repeats():
    client = AsterRestClient(
        AsterConfiguration(
            api_user=ASTER_USER_INFO["api_user"],
            api_signer=ASTER_USER_INFO["api_signer"],
            api_private_key=ASTER_USER_INFO["api_private_key"],
        )
    )
    with patch("exchanges.aster_rest.time.time", return_value=1000.0):
        first = client._next_timestamp_ms()
        second = client._next_timestamp_ms()
        third = client._next_timestamp_ms()
    assert second == first + 1
    assert third == second + 1


@pytest.mark.asyncio
async def test_fetch_positions_filters_dust_with_position_side_both():
    bot = _make_bot()
    bot._ws_positions_cache = None
    bot._ws_positions_cache_ts = 0.0
    bot.cca = SimpleNamespace(
        fetch_position_risk=AsyncMock(
            return_value=[
                {
                    "symbol": "BTCUSDT",
                    "positionAmt": "0.0000000000001",
                    "positionSide": "BOTH",
                    "entryPrice": "0",
                },
                {
                    "symbol": "ETHUSDT",
                    "positionAmt": "0.5",
                    "positionSide": "LONG",
                    "entryPrice": "3000",
                },
            ]
        )
    )
    positions = await bot.fetch_positions()
    symbols = {(p["symbol"], p["position_side"]): p for p in positions}
    assert ("BTC/USDT:USDT", "long") not in symbols
    assert ("BTC/USDT:USDT", "short") not in symbols
    assert symbols[("ETH/USDT:USDT", "long")]["size"] == 0.5


@pytest.mark.asyncio
async def test_handle_public_ws_message_rejects_nan_bid():
    bot = _make_bot()
    bot._ws_tickers_cache = {}
    bot._ws_ticker_event_times = {}
    bot._ws_last_message_ms = 0
    await bot._handle_public_ws_message(
        {"s": "BTCUSDT", "E": 1710007000000, "b": "nan", "a": "70000.5"},
        "bookTicker",
    )
    assert "BTC/USDT:USDT" not in bot._ws_tickers_cache


@pytest.mark.asyncio
async def test_handle_public_ws_message_rejects_infinite_ask():
    bot = _make_bot()
    bot._ws_tickers_cache = {}
    bot._ws_ticker_event_times = {}
    bot._ws_last_message_ms = 0
    await bot._handle_public_ws_message(
        {"s": "BTCUSDT", "E": 1710007000000, "b": "70000.0", "a": "inf"},
        "bookTicker",
    )
    assert "BTC/USDT:USDT" not in bot._ws_tickers_cache


@pytest.mark.asyncio
async def test_cancel_all_open_orders_returns_list_response_unchanged():
    client = AsterRestClient(
        AsterConfiguration(
            api_user=ASTER_USER_INFO["api_user"],
            api_signer=ASTER_USER_INFO["api_signer"],
            api_private_key=ASTER_USER_INFO["api_private_key"],
        )
    )
    fake_list = [{"orderId": 1, "status": "CANCELED"}, {"orderId": 2, "status": "CANCELED"}]
    with patch.object(client, "_private_request_json", AsyncMock(return_value=fake_list)):
        result = await client.cancel_all_open_orders("BTC/USDT:USDT")
    assert result == fake_list


@pytest.mark.asyncio
async def test_account_config_update_invalidates_positions_cache_on_mode_flip(caplog):
    import logging as _logging

    bot = _make_bot()
    bot._aster_dual_side_position = False
    bot._ws_positions_cache = [
        {"symbol": "BTC/USDT:USDT", "position_side": "long", "size": 0.02, "price": 70000.0},
    ]
    bot._ws_positions_cache_ts = 5.0
    with caplog.at_level(_logging.WARNING):
        await bot._handle_private_ws_message(
            {"e": "ACCOUNT_CONFIG_UPDATE", "E": 1710008100000, "pm": True},
            "v3",
        )
    assert bot._aster_dual_side_position is True
    assert bot._ws_positions_cache == []
    assert bot._ws_positions_cache_ts == 0.0
    assert any("position mode changed" in rec.message.lower() for rec in caplog.records)


@pytest.mark.asyncio
async def test_account_config_update_noop_when_mode_unchanged():
    bot = _make_bot()
    bot._aster_dual_side_position = True
    cached = [
        {"symbol": "BTC/USDT:USDT", "position_side": "long", "size": 0.02, "price": 70000.0},
    ]
    bot._ws_positions_cache = list(cached)
    bot._ws_positions_cache_ts = 5.0
    await bot._handle_private_ws_message(
        {"e": "ACCOUNT_CONFIG_UPDATE", "E": 1710008200000, "pm": True},
        "v3",
    )
    assert bot._aster_dual_side_position is True
    assert bot._ws_positions_cache == cached
    assert bot._ws_positions_cache_ts == 5.0


@pytest.mark.asyncio
async def test_keepalive_loop_survives_transient_failure(monkeypatch):
    config = AsterWebsocketConfig(keepalive_interval_seconds=1.0, forced_reconnect_seconds=86400.0)
    rest_client = SimpleNamespace(
        keepalive_listen_key=AsyncMock(
            side_effect=[RuntimeError("boom"), None, asyncio.CancelledError()]
        )
    )
    mgr = AsterWebsocketManager(config, rest_client)
    mgr._listen_key = "fake-listen-key"
    sleep_calls: list[float] = []

    async def fake_sleep(seconds):
        sleep_calls.append(float(seconds))
        if len(sleep_calls) >= 4:
            mgr._stop.set()

    monkeypatch.setattr("exchanges.aster_ws.asyncio.sleep", fake_sleep)

    try:
        await mgr._keepalive_loop()
    except asyncio.CancelledError:
        pass

    assert rest_client.keepalive_listen_key.await_count >= 2
    assert any(abs(s - min(config.keepalive_interval_seconds, 300.0)) < 1e-6 for s in sleep_calls)
