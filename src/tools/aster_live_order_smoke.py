"""
Aster live order smoke test.

This is an explicit manual tool for risky live-account verification.
It is intentionally not part of the normal pytest suite.

What it does:
- loads the configured Aster account
- starts the private/public websocket handlers
- places a tiny post-only order far from the market
- checks whether the order is detected via REST and websocket state
- cancels the order
- checks whether cancellation is detected via REST and websocket state

Safety measures:
- requires --confirm-live
- uses post-only orders
- prices the order away from the current bid/ask
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import sys
import time

import aiohttp
import aiohttp.connector as _aiohttp_connector

if sys.platform == "win32":
    _aiohttp_connector.DefaultResolver = aiohttp.ThreadedResolver

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from config_utils import format_config, load_config
from exchanges.aster import AsterBot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("aster-live-smoke")


def round_dn(value: float, step: float) -> float:
    if step <= 0:
        return value
    return math.floor(value / step) * step


def round_up(value: float, step: float) -> float:
    if step <= 0:
        return value
    return math.ceil(value / step) * step


async def wait_for(predicate, timeout: float = 15.0, interval: float = 0.5):
    start = time.monotonic()
    attempt = 0
    while time.monotonic() - start < timeout:
        attempt += 1
        result = await predicate()
        if result:
            log.info("wait_for success after %s attempts in %.2fs", attempt, time.monotonic() - start)
            return result
        log.info("wait_for pending attempt=%s elapsed=%.2fs", attempt, time.monotonic() - start)
        await asyncio.sleep(interval)
    log.warning("wait_for timeout after %.2fs", time.monotonic() - start)
    return None


async def run_smoke_test(
    config_path: str,
    symbol: str,
    *,
    probe_reduce_only_dust: bool = False,
    dust_position_side: str = "long",
    dust_qty: float | None = None,
) -> None:
    log.info("loading config %s", config_path)
    config = format_config(load_config(config_path, verbose=False), verbose=False)
    config["live"]["time_in_force"] = "post_only"
    bot = AsterBot(config)
    bot._test_updates = []

    def handle_order_update(updates):
        log.info("WS order update batch size=%s", len(updates or []))
        for update in updates or []:
            log.info("WS order update item=%s", update)
        bot._test_updates.extend(updates)
        if updates:
            bot.execution_scheduled = True

    bot.handle_order_update = handle_order_update

    ws_task = None
    try:
        log.info("initializing Aster bot for symbol=%s user=%s", symbol, config["live"]["user"])
        await bot.init_markets(verbose=False)
        if symbol not in bot.markets_dict:
            raise ValueError(f"{symbol} not found in Aster markets")
        log.info("market metadata loaded for %s", symbol)
        log.info(
            "market settings qty_step=%s price_step=%s min_qty=%s min_cost=%s max_leverage=%s",
            bot.qty_steps[symbol],
            bot.price_steps[symbol],
            bot.min_qtys[symbol],
            bot.min_costs[symbol],
            bot.max_leverage[symbol],
        )
        balance = await bot.fetch_balance()
        log.info("initial collateral balance=%s", balance)
        try:
            dual_side = await bot.cca.get_position_mode()
            log.info("position mode dual=%s", dual_side)
        except Exception as exc:
            log.warning("position mode read failed: %s", exc)
        try:
            multi_assets = await bot.cca.get_multi_assets_mode()
            log.info("multi assets mode=%s", multi_assets)
        except Exception as exc:
            log.warning("multi-assets mode read failed: %s", exc)

        log.info("starting websocket manager")
        ws_task = asyncio.create_task(bot.watch_orders())
        await asyncio.sleep(3.0)
        log.info(
            "post-ws startup caches balance_ts=%.3f positions_ts=%.3f orders_ts=%.3f tickers_ts=%.3f",
            bot._ws_balance_cache_ts,
            bot._ws_positions_cache_ts,
            bot._ws_open_orders_cache_ts,
            bot._ws_tickers_cache_ts,
        )

        tickers = await bot.fetch_tickers()
        ticker = tickers[symbol]
        bid = float(ticker["bid"])
        ask = float(ticker["ask"])
        qty_step = float(bot.qty_steps[symbol])
        price_step = float(bot.price_steps[symbol])
        min_cost = float(bot.min_costs[symbol])
        min_qty = float(bot.min_qtys[symbol])

        # Put the order safely away from the market while still keeping notional above min_cost.
        price = round_dn(bid * 0.85, price_step)
        qty = max(min_qty, round_up((min_cost * 1.1) / max(price, price_step), qty_step))
        client_order_id = bot.format_custom_id_single(0)

        print(f"TEST_SYMBOL {symbol}")
        print(f"BEST_BID {bid}")
        print(f"BEST_ASK {ask}")

        if probe_reduce_only_dust:
            position_side = "short" if str(dust_position_side).lower() == "short" else "long"
            side = "buy" if position_side == "short" else "sell"
            dust_price = (
                round_dn(bid * 0.85, price_step)
                if side == "buy"
                else round_up(ask * 1.15, price_step)
            )
            requested_qty = float(dust_qty) if dust_qty is not None else min_qty / 2.0
            dust_client_order_id = bot.format_custom_id_single(1)
            print(f"DUST_PROBE True")
            print(f"DUST_SIDE {side}")
            print(f"DUST_POSITION_SIDE {position_side}")
            print(f"DUST_QTY {requested_qty}")
            print(f"DUST_PRICE {dust_price}")
            log.info(
                "submitting reduce-only dust probe side=%s position_side=%s qty=%s min_qty=%s price=%s",
                side,
                position_side,
                requested_qty,
                min_qty,
                dust_price,
            )
            created = await bot.execute_order(
                {
                    "symbol": symbol,
                    "side": side,
                    "position_side": position_side,
                    "qty": requested_qty,
                    "price": dust_price,
                    "type": "limit",
                    "reduce_only": True,
                    "custom_id": dust_client_order_id,
                }
            )
            print(f"DUST_CREATE_RESULT {created}")
            dust_order_id = created.get("id") if isinstance(created, dict) else ""
            print(f"DUST_ACCEPTED {bool(dust_order_id)}")
            if dust_order_id:
                cancelled = await bot.execute_cancellation(
                    {
                        "id": dust_order_id,
                        "symbol": symbol,
                        "clientOrderId": dust_client_order_id,
                    }
                )
                print(f"DUST_CANCEL_RESULT {cancelled}")
            return

        print(f"TEST_PRICE {price}")
        print(f"TEST_QTY {qty}")
        print(f"CLIENT_ORDER_ID {client_order_id}")
        log.info("submitting post-only order far from market bid=%s ask=%s price=%s qty=%s", bid, ask, price, qty)

        created = await bot.execute_order(
            {
                "symbol": symbol,
                "side": "buy",
                "position_side": "long",
                "qty": qty,
                "price": price,
                "type": "limit",
                "reduce_only": False,
                "custom_id": client_order_id,
            }
        )
        print(f"CREATE_RESULT {created}")
        order_id = created.get("id")
        if not order_id:
            print("ORDER_CREATED False")
            log.error("order creation returned no id")
            return
        print("ORDER_CREATED True")
        print(f"ORDER_ID {order_id}")
        log.info("order created id=%s client_id=%s", order_id, client_order_id)

        async def rest_detect():
            orders = await bot.fetch_open_orders()
            log.info("REST open orders count=%s", len(orders))
            for order in orders:
                if str(order.get("id")) == str(order_id) or str(order.get("clientOrderId")) == client_order_id:
                    return order
            return None

        async def ws_detect():
            log.info(
                "WS cache open_orders=%s ws_updates=%s",
                len(bot._ws_open_orders_cache or []),
                len(bot._test_updates),
            )
            for order in (bot._ws_open_orders_cache or []):
                if str(order.get("id")) == str(order_id):
                    return order
            for order in bot._test_updates:
                if str(order.get("id")) == str(order_id):
                    return order
            return None

        rest_seen = await wait_for(rest_detect, timeout=15.0)
        ws_seen = await wait_for(ws_detect, timeout=15.0)
        print(f"REST_DETECTED {bool(rest_seen)}")
        print(f"WS_DETECTED {bool(ws_seen)}")
        if rest_seen:
            print(f"REST_ORDER {rest_seen}")
        if ws_seen:
            print(f"WS_ORDER {ws_seen}")
        if not rest_seen:
            log.warning("order not detected by REST within timeout")
        if not ws_seen:
            log.warning("order not detected by websocket within timeout")

        log.info("submitting cancellation for order id=%s", order_id)
        cancelled = await bot.execute_cancellation(
            {"id": order_id, "symbol": symbol, "clientOrderId": client_order_id}
        )
        print(f"CANCEL_RESULT {cancelled}")

        async def rest_gone():
            orders = await bot.fetch_open_orders()
            log.info("REST open orders count after cancel=%s", len(orders))
            for order in orders:
                if str(order.get("id")) == str(order_id):
                    return None
            return True

        async def ws_gone():
            log.info(
                "WS cache open_orders after cancel=%s",
                len(bot._ws_open_orders_cache or []),
            )
            for order in (bot._ws_open_orders_cache or []):
                if str(order.get("id")) == str(order_id):
                    return None
            return True

        rest_cancelled = await wait_for(rest_gone, timeout=15.0)
        ws_cancelled = await wait_for(ws_gone, timeout=15.0)
        print(f"REST_CANCEL_DETECTED {bool(rest_cancelled)}")
        print(f"WS_CANCEL_DETECTED {bool(ws_cancelled)}")
        if not rest_cancelled:
            log.warning("cancellation not observed by REST within timeout")
        if not ws_cancelled:
            log.warning("cancellation not observed by websocket within timeout")
    finally:
        log.info("shutting down smoke test")
        bot.stop_websocket = True
        try:
            await bot.ws_manager.close()
        except Exception:
            pass
        if ws_task is not None:
            ws_task.cancel()
            try:
                await ws_task
            except Exception:
                pass
        try:
            await bot.close()
        except Exception:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Manual Aster live order smoke test")
    parser.add_argument(
        "config_path",
        nargs="?",
        default="configs/hype_top_aster.json",
        help="Path to config file",
    )
    parser.add_argument(
        "--symbol",
        default="HYPE/USDT:USDT",
        help="Symbol to test",
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="Required safety flag for live-account order placement",
    )
    parser.add_argument(
        "--probe-reduce-only-dust",
        action="store_true",
        help="Submit one reduce-only post-only order below minQty, then cancel if accepted",
    )
    parser.add_argument(
        "--dust-position-side",
        choices=("long", "short"),
        default="long",
        help="Position side to close for --probe-reduce-only-dust",
    )
    parser.add_argument(
        "--dust-qty",
        type=float,
        default=None,
        help="Dust quantity to test; default is min_qty / 2",
    )
    args = parser.parse_args()

    if not args.confirm_live:
        raise SystemExit(
            "Refusing to run live order smoke test without --confirm-live"
        )

    asyncio.run(
        run_smoke_test(
            args.config_path,
            args.symbol,
            probe_reduce_only_dust=args.probe_reduce_only_dust,
            dust_position_side=args.dust_position_side,
            dust_qty=args.dust_qty,
        )
    )


if __name__ == "__main__":
    main()
