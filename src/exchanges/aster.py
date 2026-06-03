from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from config_utils import require_live_value
from ccxt.base.errors import NetworkError, RateLimitExceeded
from exchanges.aster_rest import (
    ASTER_STABLE_ASSETS,
    AsterAPIError,
    AsterConfiguration,
    AsterExecutionStatusUnknown,
    AsterRestClient,
    passivbot_symbol_to_aster_symbol,
    _safe_bool,
    _safe_float,
    _safe_int,
    aster_symbol_to_passivbot_symbol,
)
from exchanges.aster_ws import AsterWebsocketConfig, AsterWebsocketManager
from passivbot import Passivbot, custom_id_to_snake, logging, round_, round_dn, round_up
from utils import utc_ms


class AsterPhaseNotReadyError(RuntimeError):
    pass


def _first_present_value(row: dict[str, Any], *fields: str) -> Any:
    for field in fields:
        value = row.get(field)
        if value not in (None, ""):
            return value
    return None


def _wallet_balance_value(row: dict[str, Any]) -> Any:
    return _first_present_value(row, "walletBalance", "wb", "crossWalletBalance", "cw")


class AsterBot(Passivbot):
    def __init__(self, config: dict):
        super().__init__(config)
        self.id = "aster"
        self.quote = "USDT"
        # Aster supports dual-side (hedge) mode. The effective mode follows live.hedge_mode via
        # _effective_hedge_mode(); see update_exchange_config() which reconciles it with the account.
        self.hedge_mode = True
        self.live_trading_ready = True
        self._aster_multi_assets_mode: Optional[bool] = None
        self._aster_dual_side_position: Optional[bool] = None
        self._ws_private_cache_max_age = 30.0
        self._ws_public_cache_max_age = 10.0
        self._ws_balance_cache: Optional[float] = None
        self._ws_balance_cache_ts = 0.0
        self._ws_balance_assets_cache: dict[str, dict[str, Any]] = {}
        self._ws_positions_cache: Optional[list[dict]] = None
        self._ws_positions_cache_ts = 0.0
        self._ws_open_orders_cache: Optional[list[dict]] = None
        self._ws_open_orders_cache_ts = 0.0
        self._ws_tickers_cache: dict[str, dict[str, float]] = {}
        self._ws_tickers_cache_ts = 0.0
        self._ws_private_last_message_ms = 0
        self._ws_public_last_message_ms = 0
        self._ws_order_event_times: dict[str, int] = {}
        self._ws_ticker_event_times: dict[str, int] = {}
        self._ws_fill_events_cache: dict[str, dict] = {}
        self._ws_fill_events_max = 2000
        self._aster_order_detail_cache: dict[tuple[str, str], tuple[str, str, Any, str, float]] = {}
        self._ws_order_event_times_max = 5000
        self._aster_order_detail_cache_max = 5000
        self._private_reconcile_lock = asyncio.Lock()
        self._last_private_reconcile_s = 0.0
        self._private_reconcile_interval_s = 30.0

    def create_ccxt_sessions(self):
        self.aster_config = AsterConfiguration.from_user_info(self.user_info)
        self.cca = AsterRestClient(self.aster_config)
        self.ccp = None
        self.ws_manager = AsterWebsocketManager(
            AsterWebsocketConfig.from_credentials(self.aster_config),
            self.cca,
        )

    async def start_bot(self):
        await super().start_bot()

    async def init_markets(self, verbose: bool = True):
        return await super().init_markets(verbose)

    async def determine_utc_offset(self, verbose: bool = True):
        server_time = await self.cca.fetch_time()
        if server_time is None:
            self.utc_offset = 0
        else:
            self.utc_offset = round((server_time - utc_ms()) / (1000 * 60 * 60)) * (
                1000 * 60 * 60
            )
        if verbose:
            logging.info(f"Exchange time offset is {self.utc_offset}ms compared to UTC")

    def symbol_is_eligible(self, symbol: str) -> bool:
        return symbol in self.markets_dict and bool(self.markets_dict[symbol].get("active", True))

    def set_market_specific_settings(self):
        super().set_market_specific_settings()
        for symbol, market in self.markets_dict.items():
            limits = market.get("limits", {})
            precision = market.get("precision", {})
            info = market.get("info", {})
            amount_limits = limits.get("amount", {})
            cost_limits = limits.get("cost", {})
            qty_step = float(precision.get("amount") or 0.0)
            min_qty = float(
                amount_limits.get("min")
                if amount_limits.get("min") not in (None, "")
                else qty_step
            )
            self.min_costs[symbol] = float(cost_limits.get("min") or 0.0)
            self.min_qtys[symbol] = min_qty
            self.qty_steps[symbol] = qty_step
            self.price_steps[symbol] = float(precision.get("price") or 0.0)
            self.c_mults[symbol] = float(market.get("contractSize", 1.0) or 1.0)
            self.max_leverage[symbol] = int(
                float(info.get("maxLeverage") or info.get("max_leverage") or 0.0)
            )

    def _private_cache_is_fresh(self, ts_value: float) -> bool:
        return ts_value > 0.0 and (time.monotonic() - ts_value) <= self._ws_private_cache_max_age

    def _public_cache_is_fresh(self, ts_value: float) -> bool:
        return ts_value > 0.0 and (time.monotonic() - ts_value) <= self._ws_public_cache_max_age

    def _public_ws_symbols(self) -> list[str]:
        symbols = set(getattr(self, "active_symbols", []) or [])
        if not symbols:
            approved = getattr(self, "approved_coins_minus_ignored_coins", {})
            for group in approved.values():
                symbols.update(group)
        return sorted(sym for sym in symbols if sym in self.markets_dict)

    def _order_cache_key(self, symbol: str, order_id: Any) -> tuple[str, str]:
        return symbol, str(order_id)

    def _cache_order_details(
        self,
        symbol: str,
        order_id: Any,
        client_order_id: str = "",
        pb_order_type: str = "",
        reduce_only: Any = None,
        position_side: Any = "",
    ) -> None:
        if not symbol or order_id in (None, ""):
            return
        client_order_id = str(client_order_id or "")
        pb_order_type = str(pb_order_type or (custom_id_to_snake(client_order_id) if client_order_id else "unknown"))
        self._aster_order_detail_cache[self._order_cache_key(symbol, order_id)] = (
            client_order_id,
            pb_order_type,
            reduce_only,
            str(position_side or ""),
            time.monotonic(),
        )
        self._prune_order_detail_cache()

    def _get_cached_order_details(self, symbol: str, order_id: Any) -> tuple[str, str, Any, str]:
        cached = self._aster_order_detail_cache.get(self._order_cache_key(symbol, order_id))
        if cached is None:
            return "", "unknown", None, ""
        if len(cached) == 2:
            return cached[0], cached[1], None, ""
        return cached[0], cached[1], cached[2], cached[3]

    def _prune_order_detail_cache(self) -> None:
        overflow = len(self._aster_order_detail_cache) - self._aster_order_detail_cache_max
        if overflow <= 0:
            return
        ordered_keys = sorted(
            self._aster_order_detail_cache,
            key=lambda key: (
                self._aster_order_detail_cache[key][4]
                if len(self._aster_order_detail_cache[key]) >= 5
                else 0.0
            ),
        )
        for key in ordered_keys[:overflow]:
            self._aster_order_detail_cache.pop(key, None)

    def _prune_ws_order_event_times(self) -> None:
        overflow = len(self._ws_order_event_times) - self._ws_order_event_times_max
        if overflow <= 0:
            return
        for key in list(self._ws_order_event_times)[:overflow]:
            self._ws_order_event_times.pop(key, None)

    def _prune_ws_fill_events(self) -> None:
        if len(self._ws_fill_events_cache) <= self._ws_fill_events_max:
            return
        ordered_ids = sorted(
            self._ws_fill_events_cache,
            key=lambda key: self._ws_fill_events_cache[key].get("timestamp", 0),
        )
        trim_count = max(0, len(ordered_ids) - self._ws_fill_events_max)
        for event_id in ordered_ids[:trim_count]:
            self._ws_fill_events_cache.pop(event_id, None)

    def _prune_order_state_caches(self) -> None:
        cap = self._ws_fill_events_max
        if len(self._ws_order_event_times) > cap:
            ordered = sorted(
                self._ws_order_event_times.items(), key=lambda kv: kv[1]
            )
            trim = len(ordered) - cap
            for order_id, _ in ordered[:trim]:
                self._ws_order_event_times.pop(order_id, None)
        if len(self._aster_order_detail_cache) > cap:
            trim = len(self._aster_order_detail_cache) - cap
            for key in list(self._aster_order_detail_cache.keys())[:trim]:
                self._aster_order_detail_cache.pop(key, None)

    def _effective_hedge_mode(self) -> bool:
        return bool(self._config_hedge_mode and self.hedge_mode)

    def _both_position_sides_enabled(self) -> bool:
        long_on = float(self.bot_value("long", "total_wallet_exposure_limit") or 0.0) > 0.0
        short_on = float(self.bot_value("short", "total_wallet_exposure_limit") or 0.0) > 0.0
        return long_on and short_on

    def _is_dust_position(self, symbol: str, position_amt: float) -> bool:
        if position_amt == 0.0:
            return True
        qty_step = 0.0
        qty_steps = getattr(self, "qty_steps", None)
        if isinstance(qty_steps, dict):
            qty_step = float(qty_steps.get(symbol, 0.0) or 0.0)
        return qty_step > 0.0 and abs(position_amt) < qty_step / 2.0

    def _raw_symbol_to_symbol(self, raw_symbol: str, raw: Optional[dict[str, Any]] = None) -> str:
        raw_symbol = str(raw_symbol or "").upper()
        if not raw_symbol:
            return ""
        try:
            return self.get_symbol_id_inv(raw_symbol)
        except Exception:
            raw = raw or {}
            return aster_symbol_to_passivbot_symbol(
                raw_symbol,
                base_asset=str(raw.get("baseAsset") or raw.get("baseAssetName") or "").upper(),
                quote_asset=str(raw.get("quoteAsset") or raw.get("marginAsset") or "").upper(),
                margin_asset=str(raw.get("marginAsset") or raw.get("quoteAsset") or "").upper(),
            )

    def _normalize_order_position_side(self, raw_order: dict[str, Any]) -> str:
        raw_ps = str(
            raw_order.get("positionSide")
            or raw_order.get("position_side")
            or raw_order.get("ps")
            or ""
        ).lower()
        if raw_ps in {"long", "short"}:
            return raw_ps
        side = str(raw_order.get("side") or "").lower()
        reduce_only = _safe_bool(
            raw_order.get("reduceOnly", raw_order.get("reduce_only")),
            default=False,
        )
        if reduce_only:
            return "long" if side == "sell" else "short"
        return "long" if side == "buy" else "short"

    @staticmethod
    def _infer_position_side(
        side: Any,
        *,
        position_side_hint: Any = "",
        reduce_only: Any = None,
        realized_pnl: Any = 0.0,
    ) -> str:
        """Single source of truth for a fill's position side, shared by the WS and REST paths so
        they can never disagree. In hedge mode Aster sends an explicit LONG/SHORT and we use it.
        In one-way mode (positionSide=BOTH/missing) we decide open-vs-close: a trade is a CLOSE
        when it is reduce-only or realizes non-zero PnL. A buy that opens -> long / that closes ->
        short; a sell that opens -> short / that closes -> long."""
        ps = str(position_side_hint or "").lower()
        if ps in {"long", "short"}:
            return ps
        side = str(side or "").lower()
        is_close = _safe_bool(reduce_only, default=False) or _safe_float(realized_pnl) != 0.0
        if side == "buy":
            return "short" if is_close else "long"
        return "long" if is_close else "short"

    def _normalize_trade_position_side(self, raw_trade: dict[str, Any], pnl: float) -> str:
        side = str(raw_trade.get("side") or "").lower()
        if not side:
            side = "buy" if _safe_bool(raw_trade.get("buyer"), default=False) else "sell"
        return self._infer_position_side(
            side,
            position_side_hint=raw_trade.get("positionSide"),
            reduce_only=raw_trade.get("reduceOnly", raw_trade.get("reduce_only")),
            realized_pnl=pnl,
        )

    def _target_multi_assets_mode(self) -> Optional[bool]:
        if self.aster_config.balance_mode == "single_asset":
            return False
        if self.aster_config.balance_mode == "multi_asset_stables":
            return True
        return None

    def _extract_account_collateral_balance(
        self,
        account: dict[str, Any],
        *,
        multi_assets_mode: bool,
    ) -> float:
        # Passivbot's `balance` must be wallet balance EXCLUDING unrealized PnL, the same
        # convention every other connector uses (e.g. Binance's totalCrossWalletBalance).
        # `totalMarginBalance` = wallet + uPnL, and `availableBalance` is reduced by used margin;
        # both swing with the market, which would distort wallet-exposure sizing and double-count
        # uPnL in `equity = balance + upnl`. So neither is used here.
        assets = account.get("assets", []) if isinstance(account, dict) else []
        if not multi_assets_mode:
            if account.get("totalCrossWalletBalance") not in (None, ""):
                return _safe_float(account.get("totalCrossWalletBalance"))
            if account.get("totalWalletBalance") not in (None, ""):
                return _safe_float(account.get("totalWalletBalance"))
            for asset in assets:
                if str(asset.get("asset") or "").upper() == self.quote:
                    return _safe_float(_wallet_balance_value(asset))
            return 0.0

        # In Aster multi-assets mode, collateral is the sum of stable-asset wallet balances.
        # Sum cross/wallet balances (not marginBalance/availableBalance) so the total excludes
        # uPnL and isn't over-counted across stables.
        total = 0.0
        for asset in assets:
            asset_name = str(asset.get("asset") or "").upper()
            if asset_name not in ASTER_STABLE_ASSETS:
                continue
            if not _safe_bool(asset.get("marginAvailable"), default=True):
                continue
            total += _safe_float(_wallet_balance_value(asset))
        return total

    def _merge_balance_asset_rows(
        self, rows: list[dict[str, Any]], *, replace: bool = False
    ) -> None:
        if replace:
            self._ws_balance_assets_cache = {}
        for row in rows:
            asset = str(row.get("a") or row.get("asset") or "").upper()
            if not asset:
                continue
            merged = dict(self._ws_balance_assets_cache.get(asset, {}))
            merged.update({k: v for k, v in row.items() if v is not None})
            merged["asset"] = asset
            self._ws_balance_assets_cache[asset] = merged

    async def _get_multi_assets_mode(self) -> bool:
        if self._aster_multi_assets_mode is not None:
            return self._aster_multi_assets_mode
        target = self._target_multi_assets_mode()
        if target is not None:
            self._aster_multi_assets_mode = target
            return target
        self._aster_multi_assets_mode = await self.cca.get_multi_assets_mode()
        return self._aster_multi_assets_mode

    def _normalize_order_response(self, executed: dict[str, Any], order: Optional[dict[str, Any]] = None) -> dict:
        if not isinstance(executed, dict):
            return {}
        raw_symbol = executed.get("symbol") or (order or {}).get("symbol")
        symbol = (
            raw_symbol
            if isinstance(raw_symbol, str) and "/" in raw_symbol
            else self._raw_symbol_to_symbol(str(raw_symbol or ""), executed)
        )
        side = str(executed.get("side") or (order or {}).get("side") or "").lower()
        normalized = dict(executed)
        normalized["id"] = str(executed.get("orderId") or executed.get("id") or "")
        normalized["symbol"] = symbol
        normalized["side"] = side
        normalized["position_side"] = self._normalize_order_position_side(
            {
                "positionSide": executed.get("positionSide") or (order or {}).get("position_side"),
                "side": side or (order or {}).get("side"),
                "reduceOnly": executed.get("reduceOnly", (order or {}).get("reduce_only")),
            }
        )
        normalized["qty"] = _safe_float(
            executed.get("origQty") or executed.get("quantity") or executed.get("executedQty") or (order or {}).get("qty")
        )
        normalized["price"] = _safe_float(executed.get("price") or (order or {}).get("price"))
        normalized["clientOrderId"] = executed.get("clientOrderId") or (order or {}).get("custom_id")
        normalized["reduceOnly"] = _safe_bool(
            executed.get("reduceOnly", (order or {}).get("reduce_only")),
            default=False,
        )
        normalized["status"] = str(executed.get("status") or "").lower()
        normalized["timestamp"] = _safe_int(executed.get("time") or executed.get("updateTime"))
        self._cache_order_details(
            normalized["symbol"],
            normalized["id"],
            normalized.get("clientOrderId") or "",
            custom_id_to_snake(str(normalized.get("clientOrderId") or "")) if normalized.get("clientOrderId") else "unknown",
            normalized.get("reduceOnly"),
            executed.get("positionSide") or (order or {}).get("position_side"),
        )
        return normalized

    def _validate_order(self, order: dict) -> Optional[str]:
        symbol = order["symbol"]
        qty = abs(float(order["qty"]))
        order_type = str(order.get("type", "limit")).lower()
        reduce_only = _safe_bool(order.get("reduce_only"), default=False)
        if order_type == "market" and not self.live_value("market_orders_allowed"):
            return "market orders are disabled by config"
        if qty <= 0.0:
            return f"qty {qty} rounded to zero for step {self.qty_steps.get(symbol, 0.0)}"
        min_qty = float(self.min_qtys.get(symbol, 0.0) or 0.0)
        if min_qty and qty < min_qty and not reduce_only:
            return f"qty {qty} below min_qty {min_qty}"
        # Exchanges allow reduce-only orders below MIN_NOTIONAL so a small residual position can
        # still be closed; only enforce min notional on opening orders.
        if order_type != "market" and not reduce_only:
            price = float(order.get("price") or 0.0)
            min_cost = float(self.min_costs.get(symbol, 0.0) or 0.0)
            cost = qty * price * float(self.c_mults.get(symbol, 1.0) or 1.0)
            if min_cost and cost + 1e-12 < min_cost:
                return f"cost {cost} below min_cost {min_cost}"
        return None

    async def fetch_balance(self) -> float:
        if self._private_cache_is_fresh(self._ws_balance_cache_ts) and self._ws_balance_cache is not None:
            return float(self._ws_balance_cache)
        account = await self.cca.fetch_account()
        self._merge_balance_asset_rows(
            account.get("assets", []) if isinstance(account, dict) else [],
            replace=True,
        )
        multi_assets_mode = await self._get_multi_assets_mode()
        balance = self._extract_account_collateral_balance(
            account,
            multi_assets_mode=multi_assets_mode,
        )
        self._ws_balance_cache = balance
        self._ws_balance_cache_ts = time.monotonic()
        return balance

    async def fetch_positions(self):
        if self._private_cache_is_fresh(self._ws_positions_cache_ts) and self._ws_positions_cache is not None:
            await self._maybe_periodic_private_reconcile()
            return [dict(x) for x in self._ws_positions_cache]
        fetched = await self.cca.fetch_position_risk()
        positions = []
        for elm in fetched:
            raw_symbol = str(elm.get("symbol") or "").upper()
            position_amt = _safe_float(elm.get("positionAmt"))
            symbol = self._raw_symbol_to_symbol(raw_symbol, elm)
            if self._is_dust_position(symbol, position_amt):
                continue
            raw_ps = str(elm.get("positionSide") or "BOTH").upper()
            if raw_ps == "LONG":
                position_side = "long"
            elif raw_ps == "SHORT":
                position_side = "short"
            else:
                position_side = "long" if position_amt > 0.0 else "short"
            positions.append(
                {
                    "symbol": symbol,
                    "position_side": position_side,
                    "size": abs(position_amt),
                    "price": _safe_float(elm.get("entryPrice")),
                }
            )
        self._ws_positions_cache = [dict(x) for x in positions]
        self._ws_positions_cache_ts = time.monotonic()
        return positions

    async def fetch_open_orders(self, symbol: Optional[str] = None):
        if symbol is None and self._private_cache_is_fresh(self._ws_open_orders_cache_ts) and self._ws_open_orders_cache is not None:
            return [dict(x) for x in self._ws_open_orders_cache]
        fetched = await self.cca.fetch_open_orders(symbol=symbol)
        normalized: dict[str, dict] = {}
        for elm in fetched:
            order = self._normalize_order_response(elm)
            if order["id"]:
                normalized[order["id"]] = order
        result = sorted(normalized.values(), key=lambda x: x.get("timestamp", 0))
        if symbol is None:
            self._ws_open_orders_cache = [dict(x) for x in result]
            self._ws_open_orders_cache_ts = time.monotonic()
        return result

    async def fetch_tickers(self):
        if self._public_cache_is_fresh(self._ws_tickers_cache_ts) and self._ws_tickers_cache:
            return {k: dict(v) for k, v in self._ws_tickers_cache.items()}
        fetched = await self.cca.fetch_book_ticker()
        tickers = {}
        for elm in fetched:
            symbol = self._raw_symbol_to_symbol(str(elm.get("symbol") or ""), elm)
            if symbol not in self.markets_dict:
                continue
            bid = _safe_float(elm.get("bidPrice") or elm.get("bid"))
            ask = _safe_float(elm.get("askPrice") or elm.get("ask"))
            tickers[symbol] = {
                "bid": bid,
                "ask": ask,
                "last": (bid + ask) / 2 if bid and ask else bid or ask,
            }
        self._ws_tickers_cache = {k: dict(v) for k, v in tickers.items()}
        self._ws_tickers_cache_ts = time.monotonic()
        return tickers

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1m"):
        return await self.cca.fetch_ohlcv(symbol, timeframe=timeframe, limit=1000)

    async def fetch_ohlcvs_1m(
        self, symbol: str, since: Optional[float] = None, limit: Optional[int] = None
    ):
        if since is None:
            return await self.cca.fetch_ohlcv(symbol, timeframe="1m", limit=min(limit or 1500, 1500))
        remaining = int(limit or 1500)
        cursor = int(since // 60_000 * 60_000)
        all_candles: dict[int, list[float]] = {}
        while remaining > 0:
            batch_limit = min(remaining, 1500)
            batch = await self.cca.fetch_ohlcv(
                symbol,
                timeframe="1m",
                since=cursor,
                limit=batch_limit,
            )
            if not batch:
                break
            for candle in batch:
                all_candles[int(candle[0])] = candle
            if len(batch) < batch_limit:
                break
            next_cursor = int(batch[-1][0]) + 60_000
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            remaining -= len(batch)
        return sorted(all_candles.values(), key=lambda x: x[0])

    def _set_ws_positions_cache(self, positions: list[dict]) -> None:
        self._ws_positions_cache = [dict(x) for x in positions]
        self._ws_positions_cache_ts = time.monotonic()

    def _merge_ws_positions(self, raw_positions: list[dict[str, Any]]) -> None:
        # Aster ACCOUNT_UPDATE only carries the positions that CHANGED, not the full book, so we
        # merge into the existing cache instead of replacing it (a replace would drop every other
        # open symbol until the REST reconcile TTL expires). Keyed by (symbol, position_side); a
        # zero `positionAmt` means that side was closed and is removed.
        hedge = self._effective_hedge_mode()
        merged: dict[tuple[str, str], dict] = {}
        for pos in self._ws_positions_cache or []:
            merged[(pos.get("symbol"), pos.get("position_side"))] = dict(pos)
        for pos in raw_positions:
            raw_symbol = str(pos.get("s") or pos.get("symbol") or "").upper()
            symbol = self._raw_symbol_to_symbol(raw_symbol, pos)
            if not symbol:
                continue
            amt = _safe_float(pos.get("pa") or pos.get("positionAmt"))
            position_side = str(pos.get("ps") or pos.get("positionSide") or "").lower()
            if position_side not in {"long", "short"}:
                position_side = "long" if amt > 0 else "short"
            if not hedge:
                # One-way: a symbol holds a single net position whose side flips with the sign of
                # the amount. Drop any prior entry for the symbol so a long->short flip can't leave
                # a stale opposite-side row behind.
                for key in [k for k in merged if k[0] == symbol]:
                    merged.pop(key, None)
            if self._is_dust_position(symbol, amt):
                merged.pop((symbol, position_side), None)
                continue
            merged[(symbol, position_side)] = {
                "symbol": symbol,
                "position_side": position_side,
                "size": abs(amt),
                "price": _safe_float(pos.get("ep") or pos.get("entryPrice")),
            }
        self._set_ws_positions_cache(list(merged.values()))

    def _set_ws_open_orders_cache(self, orders: list[dict]) -> None:
        self._ws_open_orders_cache = [dict(x) for x in orders]
        self._ws_open_orders_cache_ts = time.monotonic()

    def _replace_ws_open_order(self, order: dict) -> None:
        existing = self._ws_open_orders_cache or []
        order_id = str(order.get("id"))
        symbol = str(order.get("symbol") or "")
        filtered = [
            elm
            for elm in existing
            if not (
                str(elm.get("id")) == order_id
                and (not symbol or str(elm.get("symbol") or "") == symbol)
            )
        ]
        filtered.append(dict(order))
        self._set_ws_open_orders_cache(sorted(filtered, key=lambda x: x.get("timestamp", 0)))

    def _remove_ws_open_order(self, order_id: Any, symbol: str = "") -> None:
        if self._ws_open_orders_cache is None:
            self._set_ws_open_orders_cache([])
            return
        filtered = [
            elm
            for elm in self._ws_open_orders_cache
            if not (
                str(elm.get("id")) == str(order_id)
                and (not symbol or str(elm.get("symbol") or "") == str(symbol))
            )
        ]
        self._set_ws_open_orders_cache(filtered)

    def _build_fill_event_from_ws_order(self, order_data: dict[str, Any], event_ts: int) -> Optional[dict]:
        trade_id = order_data.get("t")
        last_qty = _safe_float(order_data.get("l"))
        if trade_id in (None, "", "0") or last_qty <= 0.0:
            return None
        raw_symbol = str(order_data.get("s") or "").upper()
        symbol = self._raw_symbol_to_symbol(raw_symbol, order_data)
        side = str(order_data.get("S") or "").lower()
        client_order_id = str(order_data.get("c") or "")
        position_side = self._infer_position_side(
            side,
            position_side_hint=order_data.get("ps"),
            reduce_only=order_data.get("R"),
            realized_pnl=order_data.get("rp"),
        )
        fee_cost = abs(_safe_float(order_data.get("n")))
        fee_currency = str(order_data.get("N") or self.quote or "")
        event_id = f"{raw_symbol}:{trade_id}"
        event = {
            "id": event_id,
            "timestamp": _safe_int(order_data.get("T") or event_ts),
            "datetime": datetime.fromtimestamp(
                _safe_int(order_data.get("T") or event_ts) / 1000,
                tz=timezone.utc,
            ).isoformat(),
            "symbol": symbol,
            "side": side,
            "qty": last_qty,
            "price": _safe_float(order_data.get("L") or order_data.get("ap") or order_data.get("p")),
            "pnl": _safe_float(order_data.get("rp")),
            "fees": {"currency": fee_currency, "cost": fee_cost} if fee_currency or fee_cost else None,
            "pb_order_type": custom_id_to_snake(client_order_id) if client_order_id else "unknown",
            "position_side": position_side,
            "client_order_id": client_order_id,
            "raw": [{"source": "aster_ws_order_trade_update", "data": dict(order_data)}],
        }
        self._ws_fill_events_cache[event_id] = dict(event)
        self._cache_order_details(
            symbol,
            order_data.get("i"),
            client_order_id,
            event["pb_order_type"],
            order_data.get("R"),
            order_data.get("ps"),
        )
        self._prune_ws_fill_events()
        return event

    def _normalize_trade_to_fill_event(self, raw_trade: dict[str, Any], client_order_id: str = "", pb_order_type: str = "unknown") -> dict:
        raw_symbol = str(raw_trade.get("symbol") or "").upper()
        symbol = self._raw_symbol_to_symbol(raw_symbol, raw_trade)
        trade_id = _first_present_value(raw_trade, "id", "tradeId")
        side = str(raw_trade.get("side") or "").lower()
        if not side:
            side = "buy" if _safe_bool(raw_trade.get("buyer"), default=False) else "sell"
        pnl = _safe_float(
            raw_trade.get("realizedPnl")
            or raw_trade.get("realizedPNL")
            or raw_trade.get("pnl")
            or raw_trade.get("profit")
        )
        if not client_order_id:
            client_order_id = str(raw_trade.get("clientOrderId") or "")
        if not pb_order_type or pb_order_type == "unknown":
            pb_order_type = custom_id_to_snake(client_order_id) if client_order_id else "unknown"
        fee_currency = str(raw_trade.get("commissionAsset") or raw_trade.get("feeAsset") or self.quote or "")
        fee_cost = abs(_safe_float(raw_trade.get("commission") or raw_trade.get("fee")))
        return {
            "id": f"{raw_symbol}:{trade_id}",
            "timestamp": _safe_int(raw_trade.get("time") or raw_trade.get("timestamp")),
            "datetime": datetime.fromtimestamp(
                _safe_int(raw_trade.get("time") or raw_trade.get("timestamp")) / 1000,
                tz=timezone.utc,
            ).isoformat(),
            "symbol": symbol,
            "side": side,
            "qty": _safe_float(raw_trade.get("qty") or raw_trade.get("origQty") or raw_trade.get("amount")),
            "price": _safe_float(raw_trade.get("price")),
            "pnl": pnl,
            "fees": {"currency": fee_currency, "cost": fee_cost} if fee_currency or fee_cost else None,
            "pb_order_type": pb_order_type,
            "position_side": self._normalize_trade_position_side(raw_trade, pnl),
            "client_order_id": client_order_id,
            "raw": [{"source": "aster_user_trades", "data": dict(raw_trade)}],
        }

    async def _maybe_periodic_private_reconcile(self, *, force: bool = False) -> bool:
        now_s = time.monotonic()
        if not force and now_s - self._last_private_reconcile_s < self._private_reconcile_interval_s:
            return False
        async with self._private_reconcile_lock:
            now_s = time.monotonic()
            if not force and now_s - self._last_private_reconcile_s < self._private_reconcile_interval_s:
                return False
            reconciled = await self._reconcile_private_state()
            if reconciled:
                self._last_private_reconcile_s = time.monotonic()
            return reconciled

    async def _reconcile_private_state(self) -> bool:
        try:
            account = await self.cca.fetch_account()
            positions = await self.cca.fetch_position_risk()
            open_orders = await self.cca.fetch_open_orders()
        except Exception as exc:
            logging.warning("Aster REST reconciliation failed after WS reconnect: %s", exc)
            return False

        self._merge_balance_asset_rows(
            account.get("assets", []) if isinstance(account, dict) else [],
            replace=True,
        )

        fresh_positions = []
        for elm in positions:
            raw_symbol = str(elm.get("symbol") or "").upper()
            position_amt = _safe_float(elm.get("positionAmt"))
            symbol = self._raw_symbol_to_symbol(raw_symbol, elm)
            if self._is_dust_position(symbol, position_amt):
                continue
            raw_ps = str(elm.get("positionSide") or "BOTH").upper()
            position_side = "long" if raw_ps == "LONG" or (raw_ps == "BOTH" and position_amt > 0.0) else "short"
            fresh_positions.append(
                {
                    "symbol": symbol,
                    "position_side": position_side,
                    "size": abs(position_amt),
                    "price": _safe_float(elm.get("entryPrice")),
                }
            )
        self._set_ws_positions_cache(fresh_positions)

        normalized_orders = []
        for elm in open_orders:
            normalized = self._normalize_order_response(elm)
            if normalized.get("id"):
                normalized_orders.append(normalized)
        self._set_ws_open_orders_cache(normalized_orders)

        previous_balance = self.balance
        balance = self._extract_account_collateral_balance(
            account,
            multi_assets_mode=await self._get_multi_assets_mode(),
        )
        self._ws_balance_cache = balance
        self._ws_balance_cache_ts = time.monotonic()
        if previous_balance != balance:
            self.balance = balance
            await self.handle_balance_update(source="WS/REST reconcile")
        self.execution_scheduled = True
        return True

    async def _handle_private_reconnect(self, exc: Exception, mode: str) -> None:
        self._health_ws_reconnects += 1
        self._ws_balance_cache_ts = 0.0
        self._ws_positions_cache_ts = 0.0
        self._ws_open_orders_cache_ts = 0.0
        logging.warning("Aster private WS reconnect (%s): %s", mode, exc)
        await self._maybe_periodic_private_reconcile(force=True)

    async def _handle_public_reconnect(self, exc: Exception) -> None:
        self._health_ws_reconnects += 1
        self._ws_tickers_cache_ts = 0.0
        logging.warning("Aster public WS reconnect: %s", exc)

    def _build_trade_symbol_pool(self) -> list[str]:
        symbols = set(getattr(self, "active_symbols", []) or [])
        for symbol, orders in getattr(self, "open_orders", {}).items():
            if orders:
                symbols.add(symbol)
        for symbol, sides in getattr(self, "positions", {}).items():
            if sides.get("long", {}).get("size") or sides.get("short", {}).get("size"):
                symbols.add(symbol)
        approved = getattr(self, "approved_coins_minus_ignored_coins", {})
        for symbols_set in approved.values():
            symbols.update(symbols_set)
        return sorted(sym for sym in symbols if sym in self.markets_dict)

    def _extract_ws_balance_total(
        self,
        balances: list[dict[str, Any]],
        positions: Optional[list[dict[str, Any]]] = None,
    ) -> Optional[float]:
        # `positions` is accepted for call-site symmetry but intentionally unused: balance must be
        # wallet balance EXCLUDING unrealized PnL (see _extract_account_collateral_balance), so
        # position uPnL is never folded in here.
        if balances:
            self._merge_balance_asset_rows(balances, replace=False)
        merged_balances = list(self._ws_balance_assets_cache.values())
        if not merged_balances:
            return None
        if self._aster_multi_assets_mode:
            total = 0.0
            seen = False
            for balance in merged_balances:
                asset = str(balance.get("a") or balance.get("asset") or "").upper()
                if asset not in ASTER_STABLE_ASSETS:
                    continue
                if not _safe_bool(balance.get("marginAvailable"), default=True):
                    continue
                total += _safe_float(_wallet_balance_value(balance))
                seen = True
            return total if seen else None
        for balance in merged_balances:
            asset = str(balance.get("a") or balance.get("asset") or "").upper()
            if asset != self.quote:
                continue
            return _safe_float(_wallet_balance_value(balance))
        return None

    async def _handle_private_ws_message(self, payload: dict[str, Any], mode: str) -> None:
        event_type = str(payload.get("e") or payload.get("eventType") or "")
        event_time = _safe_int(payload.get("E") or payload.get("eventTime") or payload.get("T"))
        now_ms = utc_ms()
        self._ws_private_last_message_ms = now_ms
        self._ws_last_message_ms = now_ms
        if event_type == "listenKeyExpired":
            logging.warning(
                "Aster private WS listen key expired; reconnect requested. event_time=%s",
                event_time or "unknown",
            )
            return
        if event_type == "ACCOUNT_UPDATE":
            account_data = payload.get("a", {}) if isinstance(payload.get("a"), dict) else {}
            balances = account_data.get("B", []) if isinstance(account_data.get("B"), list) else []
            positions = account_data.get("P", []) if isinstance(account_data.get("P"), list) else []
            balance_total = self._extract_ws_balance_total(balances, positions)
            if balance_total is not None and balance_total >= 0.0:
                previous_balance = self.balance
                self._ws_balance_cache = balance_total
                self._ws_balance_cache_ts = time.monotonic()
                self.balance = balance_total
                if previous_balance != balance_total:
                    await self.handle_balance_update(source=f"WS:{mode}")
            if positions:
                self._merge_ws_positions(positions)
                self.execution_scheduled = True
        elif event_type == "ORDER_TRADE_UPDATE":
            order_data = payload.get("o", {}) if isinstance(payload.get("o"), dict) else {}
            order_id = str(order_data.get("i") or "")
            raw_symbol = str(order_data.get("s") or "").upper()
            symbol = self._raw_symbol_to_symbol(raw_symbol, order_data)
            if order_id:
                event_key = f"{raw_symbol or symbol}:{order_id}"
                last_seen = self._ws_order_event_times.get(event_key, 0)
                if event_time and event_time < last_seen:
                    return
                if event_time:
                    self._ws_order_event_times[event_key] = event_time
                    self._prune_ws_order_event_times()
            normalized_order = self._normalize_order_response(
                {
                    "symbol": raw_symbol,
                    "orderId": order_data.get("i"),
                    "clientOrderId": order_data.get("c"),
                    "side": order_data.get("S"),
                    "positionSide": order_data.get("ps"),
                    "reduceOnly": order_data.get("R"),
                    "origQty": order_data.get("q") or order_data.get("z"),
                    "price": order_data.get("p") or order_data.get("ap"),
                    "status": order_data.get("X"),
                    "time": order_data.get("T") or event_time,
                },
                order={"symbol": symbol},
            )
            status = str(order_data.get("X") or "").upper()
            if status in {"NEW", "PARTIALLY_FILLED"}:
                self._replace_ws_open_order(normalized_order)
            elif order_id:
                self._remove_ws_open_order(order_id, symbol)
            if status in {"FILLED", "CANCELED", "EXPIRED", "REJECTED"} and order_id:
                self._ws_order_event_times.pop(event_key, None)
                self._aster_order_detail_cache.pop(
                    self._order_cache_key(symbol, order_id), None
                )
            self._prune_order_state_caches()
            fill_event = self._build_fill_event_from_ws_order(order_data, event_time)
            if fill_event is not None:
                self.execution_scheduled = True
                await self.maybe_capture_divergence_snapshot(
                    "fill_event",
                    extra={"fill_event": fill_event, "mode": mode},
                    throttle_ms=500,
                )
            self.handle_order_update([normalized_order])
        elif event_type == "ACCOUNT_CONFIG_UPDATE":
            ac = payload.get("ac", {}) if isinstance(payload.get("ac"), dict) else {}
            if "s" in ac and "l" in ac:
                symbol = self._raw_symbol_to_symbol(str(ac.get("s") or "").upper(), ac)
                self.max_leverage[symbol] = max(
                    int(ac.get("l") or 0),
                    int(self.max_leverage.get(symbol, 0) or 0),
                )
            if "pm" in payload:
                new_mode = _safe_bool(payload.get("pm"), default=False)
                if new_mode != self._aster_dual_side_position:
                    logging.warning(
                        "Aster position mode changed mid-run: dualSidePosition %s -> %s; invalidating position cache.",
                        self._aster_dual_side_position,
                        new_mode,
                    )
                    self._ws_positions_cache = []
                    self._ws_positions_cache_ts = 0.0
                self._aster_dual_side_position = new_mode

    async def _handle_public_ws_message(self, payload: dict[str, Any], stream: Optional[str]) -> None:
        if not isinstance(payload, dict):
            return
        raw_symbol = str(payload.get("s") or "").upper()
        symbol = self._raw_symbol_to_symbol(raw_symbol, payload)
        if not symbol or symbol not in self.markets_dict:
            return
        event_time = _safe_int(payload.get("E") or payload.get("u") or payload.get("T"))
        if event_time and event_time < self._ws_ticker_event_times.get(symbol, 0):
            return
        if event_time:
            self._ws_ticker_event_times[symbol] = event_time
        now_ms = utc_ms()
        self._ws_public_last_message_ms = now_ms
        self._ws_last_message_ms = now_ms
        bid = _safe_float(payload.get("b") or payload.get("bidPrice") or payload.get("bid"))
        ask = _safe_float(payload.get("a") or payload.get("askPrice") or payload.get("ask"))
        if not math.isfinite(bid) or not math.isfinite(ask) or bid < 0.0 or ask < 0.0:
            return
        self._ws_tickers_cache[symbol] = {
            "bid": bid,
            "ask": ask,
            "last": (bid + ask) / 2 if bid and ask else bid or ask,
        }
        self._ws_tickers_cache_ts = time.monotonic()

    async def fetch_pnls(self, start_time=None, end_time=None, limit=None):
        symbol_pool = self._build_trade_symbol_pool()
        if not symbol_pool:
            return []
        per_symbol_limit = min(int(limit or 1000), 1000)
        trades: dict[str, dict] = {}
        for symbol in symbol_pool:
            if start_time is not None or end_time is not None:
                fetched = await self.cca.fetch_user_trades_range(
                    symbol,
                    start_time=int(start_time) if start_time is not None else None,
                    end_time=int(end_time) if end_time is not None else None,
                    limit=per_symbol_limit,
                )
            else:
                fetched = await self.cca.fetch_user_trades(symbol, limit=per_symbol_limit)
            for elm in fetched:
                raw_symbol = str(elm.get("symbol") or self.symbol_ids.get(symbol) or "")
                trade_id = _first_present_value(elm, "id", "tradeId")
                if trade_id in (None, ""):
                    continue
                pnl = _safe_float(
                    elm.get("realizedPnl")
                    or elm.get("realizedPNL")
                    or elm.get("pnl")
                    or elm.get("profit")
                )
                side = str(elm.get("side") or "").lower()
                if not side:
                    side = "buy" if _safe_bool(elm.get("buyer"), default=False) else "sell"
                raw_ps = str(elm.get("positionSide") or "").upper()
                order_id = _first_present_value(elm, "orderId", "orderID")
                if raw_ps in {"", "BOTH"} and pnl == 0.0 and order_id not in (None, ""):
                    _, _, reduce_only, position_side_hint = await self._get_order_details_for_trade(symbol, order_id)
                    if reduce_only is not None or position_side_hint:
                        elm = dict(elm)
                        if reduce_only is not None:
                            elm["reduceOnly"] = reduce_only
                        if position_side_hint:
                            elm["positionSide"] = position_side_hint
                normalized = {
                    "id": f"{raw_symbol}:{trade_id}",
                    "tradeId": trade_id,
                    "symbol": self._raw_symbol_to_symbol(raw_symbol, elm),
                    "timestamp": _safe_int(elm.get("time") or elm.get("timestamp")),
                    "side": side,
                    "position_side": self._normalize_trade_position_side(elm, pnl),
                    "qty": _safe_float(elm.get("qty") or elm.get("origQty") or elm.get("amount")),
                    "amount": _safe_float(elm.get("qty") or elm.get("origQty") or elm.get("amount")),
                    "price": _safe_float(elm.get("price")),
                    "pnl": pnl,
                    "fee": _safe_float(elm.get("commission") or elm.get("fee")),
                    "info": elm,
                }
                trades[normalized["id"]] = normalized
        return sorted(trades.values(), key=lambda x: x["timestamp"])

    async def _get_order_details_for_trade(self, symbol: str, order_id: Any) -> tuple[str, str, Any, str]:
        cached = self._get_cached_order_details(symbol, order_id)
        if cached[0] or cached[1] != "unknown" or cached[2] is not None or cached[3]:
            return cached
        client_order_id = ""
        pb_order_type = "unknown"
        reduce_only = None
        position_side = ""
        try:
            records = await self.cca.fetch_all_orders(symbol, order_id=int(order_id), limit=1)
        except Exception:
            records = []
        if records:
            info = records[0]
            client_order_id = str(
                info.get("clientOrderId") or info.get("origClientOrderId") or ""
            )
            pb_order_type = custom_id_to_snake(client_order_id) if client_order_id else "unknown"
            reduce_only = info.get("reduceOnly", info.get("reduce_only"))
            position_side = str(info.get("positionSide") or "")
        self._cache_order_details(symbol, order_id, client_order_id, pb_order_type, reduce_only, position_side)
        return client_order_id, pb_order_type, reduce_only, position_side

    async def fetch_fill_events(self, start_time=None, end_time=None, limit=None):
        symbol_pool = self._build_trade_symbol_pool()
        if not symbol_pool:
            return []
        per_symbol_limit = min(int(limit or 1000), 1000)
        merged_events: dict[str, dict] = {}
        for symbol in symbol_pool:
            if start_time is not None or end_time is not None:
                fetched = await self.cca.fetch_user_trades_range(
                    symbol,
                    start_time=int(start_time) if start_time is not None else None,
                    end_time=int(end_time) if end_time is not None else None,
                    limit=per_symbol_limit,
                )
            else:
                fetched = await self.cca.fetch_user_trades(symbol, limit=per_symbol_limit)
            for raw_trade in fetched:
                order_id = _first_present_value(raw_trade, "orderId", "orderID")
                client_order_id = str(raw_trade.get("clientOrderId") or "")
                pb_order_type = custom_id_to_snake(client_order_id) if client_order_id else "unknown"
                reduce_only = raw_trade.get("reduceOnly", raw_trade.get("reduce_only"))
                position_side_hint = str(raw_trade.get("positionSide") or "")
                if order_id not in (None, "") and (not client_order_id or pb_order_type == "unknown"):
                    client_order_id, pb_order_type, reduce_only, position_side_hint = await self._get_order_details_for_trade(symbol, order_id)
                if reduce_only is not None or position_side_hint:
                    raw_trade = dict(raw_trade)
                    if reduce_only is not None:
                        raw_trade["reduceOnly"] = reduce_only
                    if position_side_hint:
                        raw_trade["positionSide"] = position_side_hint
                event = self._normalize_trade_to_fill_event(
                    raw_trade,
                    client_order_id=client_order_id,
                    pb_order_type=pb_order_type,
                )
                merged_events[event["id"]] = event
        for event_id, event in self._ws_fill_events_cache.items():
            ts = _safe_int(event.get("timestamp"))
            if start_time is not None and ts < start_time:
                continue
            if end_time is not None and ts > end_time:
                continue
            merged_events[event_id] = dict(event)
        return sorted(merged_events.values(), key=lambda x: x["timestamp"])

    async def gather_fill_events(self, start_time=None, end_time=None, limit=None):
        return await self.fetch_fill_events(start_time=start_time, end_time=end_time, limit=limit)

    async def execute_order(self, order: dict) -> dict:
        normalized_order = dict(order)
        qty = abs(float(normalized_order["qty"]))
        qty_step = float(self.qty_steps.get(normalized_order["symbol"], 0.0) or 0.0)
        if qty_step > 0.0:
            qty = float(round_dn(qty, qty_step))
        normalized_order["qty"] = qty

        if normalized_order.get("price") is not None:
            price = float(normalized_order["price"])
            price_step = float(self.price_steps.get(normalized_order["symbol"], 0.0) or 0.0)
            if price_step > 0.0:
                side = str(normalized_order.get("side", "")).lower()
                if side == "buy":
                    price = float(round_dn(price, price_step))
                elif side == "sell":
                    price = float(round_up(price, price_step))
                else:
                    price = float(round_(price, price_step))
            normalized_order["price"] = price

        validation_error = self._validate_order(normalized_order)
        if validation_error:
            logging.warning("Aster order skipped: %s | %s", validation_error, normalized_order)
            return {}
        params = self.get_order_execution_params(normalized_order)
        try:
            created = await self.cca.create_order(
                symbol=normalized_order["symbol"],
                type=normalized_order.get("type", "limit"),
                side=normalized_order["side"],
                amount=qty,
                price=float(normalized_order["price"]) if normalized_order.get("price") is not None else None,
                params=params,
            )
        except AsterExecutionStatusUnknown as exc:
            client_order_id = str(params.get("newClientOrderId") or "")
            if client_order_id:
                try:
                    fetched = await self.cca.fetch_order_status(
                        normalized_order["symbol"],
                        client_order_id=client_order_id,
                    )
                    if fetched:
                        logging.warning(
                            "Aster order status was unknown, recovered by clientOrderId %s",
                            client_order_id,
                        )
                        return self._normalize_order_response(fetched, order=normalized_order)
                except Exception as readback_exc:
                    logging.warning("Aster order status readback failed after 503: %s", readback_exc)
            logging.warning("Aster order status unknown after create; deferring retry: %s", exc)
            self._ws_open_orders_cache_ts = 0.0
            self.execution_scheduled = True
            return {}
        except (RateLimitExceeded, NetworkError) as exc:
            logging.warning("Aster order create deferred after transient REST error: %s", exc)
            return {}
        return self._normalize_order_response(created, order=normalized_order)

    async def execute_cancellation(self, order: dict) -> dict:
        try:
            executed = await self.cca.cancel_order(
                order.get("id"),
                symbol=order.get("symbol"),
                client_order_id=order.get("clientOrderId") or order.get("client_order_id"),
            )
            return self._normalize_order_response(executed, order=order)
        except AsterAPIError as exc:
            if exc.code == -2011 or "unknown order" in str(exc).lower():
                logging.info(
                    "[order] cancel skipped: %s %s - order likely already gone",
                    order.get("symbol", "?"),
                    str(order.get("id", "?"))[:12],
                )
                return {}
            raise
        except AsterExecutionStatusUnknown as exc:
            try:
                fetched = await self.cca.fetch_order_status(
                    order.get("symbol"),
                    order_id=int(order["id"]) if order.get("id") not in (None, "") else None,
                    client_order_id=order.get("clientOrderId") or order.get("client_order_id"),
                )
                if fetched:
                    logging.warning("Aster cancel status was unknown; recovered order status by REST")
                    return self._normalize_order_response(fetched, order=order)
            except AsterAPIError as readback_exc:
                if readback_exc.code == -2011 or "unknown order" in str(readback_exc).lower():
                    return {}
                logging.warning("Aster cancel status readback failed after 503: %s", readback_exc)
            except Exception as readback_exc:
                logging.warning("Aster cancel status readback failed after 503: %s", readback_exc)
            logging.warning("Aster cancel status unknown; deferring retry: %s", exc)
            self._ws_open_orders_cache_ts = 0.0
            self.execution_scheduled = True
            return {}
        except (RateLimitExceeded, NetworkError) as exc:
            logging.warning("Aster order cancel deferred after transient REST error: %s", exc)
            return {}

    def did_create_order(self, executed) -> bool:
        if not isinstance(executed, dict):
            return False
        return bool(
            executed
            and (
                executed.get("id")
                or executed.get("orderId")
                or str(executed.get("status") or "").lower() in {"new", "partially_filled", "filled"}
            )
        )

    def did_cancel_order(self, executed, order=None) -> bool:
        if isinstance(executed, list) and len(executed) == 1:
            return self.did_cancel_order(executed[0], order)
        if not executed:
            return False
        status = str(executed.get("status") or "").lower()
        return bool(executed.get("id") or executed.get("orderId") or status in {"canceled", "cancelled"})

    def get_order_execution_params(self, order: dict) -> dict:
        params: dict[str, Any] = {}
        effective_hedge = self._effective_hedge_mode()
        if effective_hedge:
            position_side = str(order.get("position_side") or "").upper()
            if position_side not in {"LONG", "SHORT"}:
                raise ValueError(f"unsupported hedge-mode position_side: {order.get('position_side')}")
            params["positionSide"] = position_side
            if order.get("reduce_only"):
                side = str(order.get("side") or "").lower()
                if position_side == "LONG" and side != "sell":
                    raise ValueError("hedge-mode reduce-only long close must be SELL + LONG")
                if position_side == "SHORT" and side != "buy":
                    raise ValueError("hedge-mode reduce-only short close must be BUY + SHORT")
        else:
            params["positionSide"] = "BOTH"
            if order.get("reduce_only"):
                params["reduceOnly"] = True
        custom_id = order.get("custom_id")
        if custom_id:
            params["newClientOrderId"] = str(custom_id)[: self.custom_id_max_length]
        if str(order.get("type", "limit")).lower() == "limit":
            tif = require_live_value(self.config, "time_in_force")
            params["timeInForce"] = "GTX" if tif == "post_only" else "GTC"
        return params

    async def update_exchange_config(self):
        target_dual_side = self._effective_hedge_mode()
        # Fail fast on a config one-way mode can't represent: passivbot would try to hold both a
        # long and a short on the same symbol, which a one-way account silently nets into one.
        if not target_dual_side and self._both_position_sides_enabled():
            raise RuntimeError(
                "Aster config enables BOTH long and short but live.hedge_mode is false. "
                "One-way mode cannot hold both sides on a symbol without diverging. "
                "Set live.hedge_mode=true and restart on a flat account (no open positions/orders)."
            )
        current_dual_side = await self.cca.get_position_mode()
        if current_dual_side != target_dual_side:
            try:
                await self.cca.set_position_mode(target_dual_side)
                current_dual_side = target_dual_side
                logging.info("Aster position mode updated: dualSidePosition=%s", target_dual_side)
            except AsterAPIError as exc:
                logging.error(
                    "Aster could not set position mode to dualSidePosition=%s "
                    "(Aster rejects this while positions/orders are open): %s",
                    target_dual_side,
                    exc,
                )
        if current_dual_side != target_dual_side:
            # Account mode and strategy mode disagree: every order would carry the wrong
            # positionSide and be rejected, so refuse to trade rather than spin on rejections.
            raise RuntimeError(
                f"Aster account position mode (dualSidePosition={current_dual_side}) does not match "
                f"the configured mode (dualSidePosition={target_dual_side}). Flatten the account "
                "(close positions, cancel orders) and restart so the mode can be switched."
            )
        self._aster_dual_side_position = target_dual_side

        current_multi_assets = await self.cca.get_multi_assets_mode()
        target_multi_assets = self._target_multi_assets_mode()
        if target_multi_assets is not None and current_multi_assets != target_multi_assets:
            await self.cca.set_multi_assets_mode(target_multi_assets)
            current_multi_assets = target_multi_assets
            logging.info("Aster multi-assets mode updated: %s", target_multi_assets)
        self._aster_multi_assets_mode = current_multi_assets

    async def _refresh_max_leverage_from_brackets(self, symbols: list[str]) -> None:
        missing = [symbol for symbol in symbols if int(self.max_leverage.get(symbol, 0) or 0) <= 0]
        if not missing:
            return
        try:
            brackets = await self.cca.fetch_leverage_brackets()
        except Exception as exc:
            logging.warning("Aster leverage bracket fetch failed; using exchange rejections as cap: %s", exc)
            return
        missing_set = set(missing)
        for item in brackets:
            raw_symbol = str(item.get("symbol") or "").upper()
            symbol = self._raw_symbol_to_symbol(raw_symbol, item)
            if symbol not in missing_set:
                continue
            leverage = _safe_int(item.get("initialLeverage"), default=0) or 0
            bracket_rows = item.get("brackets") if isinstance(item.get("brackets"), list) else []
            if not leverage and bracket_rows:
                leverage = _safe_int(bracket_rows[0].get("initialLeverage"), default=0) or 0
            if leverage > 0:
                self.max_leverage[symbol] = int(leverage)

    async def update_exchange_config_by_symbols(self, symbols: list):
        await self._refresh_max_leverage_from_brackets(symbols)
        relevant_symbols = [s for s in symbols if s in self.markets_dict]
        for idx, symbol in enumerate(relevant_symbols):
            if idx > 0:
                await asyncio.sleep(0.2)
            leverage = int(self.config_get(["live", "leverage"], symbol=symbol))
            max_leverage = int(self.max_leverage.get(symbol, 0) or 0)
            if max_leverage > 0:
                leverage = min(leverage, max_leverage)
            try:
                await self.cca.change_leverage(symbol, leverage)
                logging.info("%s: set leverage to %sx", symbol, leverage)
            except AsterAPIError as exc:
                logging.error("%s: error setting leverage %s", symbol, exc)
            try:
                await self.cca.set_margin_type(symbol, "CROSSED")
                logging.info("%s: set cross margin mode", symbol)
            except AsterAPIError as exc:
                if exc.code == -4046 or "no need to change" in str(exc).lower():
                    logging.info("%s: cross margin mode already set", symbol)
                else:
                    logging.error("%s: error setting cross margin mode %s", symbol, exc)

    async def close(self):
        await self.ws_manager.close()
        await super().close()

    async def watch_orders(self):
        await self.ws_manager.run(
            private_message_callback=self._handle_private_ws_message,
            public_message_callback=self._handle_public_ws_message,
            symbols_provider=self._public_ws_symbols,
            private_reconnect_callback=self._handle_private_reconnect,
            public_reconnect_callback=self._handle_public_reconnect,
        )
