"""
Aster live REST probe.

Manual, non-order diagnostic for the Aster V3 REST client.

What it checks:
- signed account request
- exchange time
- 1-hour and multi-day userTrades range helper behavior
- leverage bracket fetch
- commission-rate fetch when available

It does not create, cancel, or modify orders.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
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
from exchanges.aster_rest import AsterConfiguration, AsterRestClient
from procedures import load_user_info

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("aster-live-rest-probe")


async def run_probe(config_path: str, symbol: str, lookback_days: float) -> None:
    config = format_config(load_config(config_path))
    user = config["live"]["user"]
    user_info = load_user_info(user)
    client = AsterRestClient(AsterConfiguration.from_user_info(user_info))
    now_ms = int(time.time() * 1000)
    try:
        server_time = await client.fetch_time()
        log.info("server_time=%s local_now=%s", server_time, now_ms)

        account = await client.fetch_account()
        log.info(
            "account signed request ok: assets=%s positions=%s",
            len(account.get("assets", []) if isinstance(account, dict) else []),
            len(account.get("positions", []) if isinstance(account, dict) else []),
        )

        one_hour_start = now_ms - 60 * 60 * 1000
        one_hour_trades = await client.fetch_user_trades_range(
            symbol,
            start_time=one_hour_start,
            end_time=now_ms,
            limit=1000,
        )
        log.info("userTrades 1h symbol=%s rows=%s", symbol, len(one_hour_trades))

        range_start = now_ms - int(max(lookback_days, 0.0) * 24 * 60 * 60 * 1000)
        ranged_trades = await client.fetch_user_trades_range(
            symbol,
            start_time=range_start,
            end_time=now_ms,
            limit=1000,
        )
        log.info("userTrades %.2fd symbol=%s rows=%s", lookback_days, symbol, len(ranged_trades))

        brackets = await client.fetch_leverage_brackets(symbol)
        log.info("leverage brackets symbol=%s rows=%s first=%s", symbol, len(brackets), brackets[:1])

        try:
            commission = await client.fetch_commission_rate(symbol)
            log.info("commissionRate symbol=%s payload=%s", symbol, commission)
        except Exception as exc:
            log.warning("commissionRate fetch failed for %s: %s", symbol, exc)
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe Aster REST without placing orders.")
    parser.add_argument("config", help="Path to passivbot config")
    parser.add_argument("--symbol", default="BTC/USDT:USDT", help="Passivbot symbol")
    parser.add_argument("--lookback-days", type=float, default=10.0)
    args = parser.parse_args()
    asyncio.run(run_probe(args.config, args.symbol, args.lookback_days))


if __name__ == "__main__":
    main()
