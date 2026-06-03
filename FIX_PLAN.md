# Aster Passivbot Fix Plan

Created: 2026-06-03

This plan turns the confirmed Aster connector review findings into an implementation
sequence. It assumes the current codebase already contains the recent verified fixes:
uPnL exclusion from wallet balance, position-cache merge by `(symbol, position_side)`,
one-way position flip handling, hedge-mode `positionSide`/`reduceOnly` handling, and
qty/price rounding.

The main risk frame is simple: the adapter works today because the live setup is
minimal. The confirmed remaining issues become much more dangerous when moving from a
single-symbol, one-way, low-churn configuration to multi-symbol trading with shorts and
many approved coins.

## External References

Use these official/current references while implementing:

- Aster Futures V3 general info:
  https://asterdex.github.io/aster-api-website/futures-v3/general-info/
- Aster Futures V3 account and trading:
  https://asterdex.github.io/aster-api-website/futures-v3/account%26trades/
- Aster futures user data stream:
  https://asterdex.github.io/aster-api-website/futures/user-data-streams/
- Aster perpetual fee schedule:
  https://docs.asterdex.com/trading/perpetuals/fees-and-specs/fees

Important doc constraints already verified:

- `GET /fapi/v3/userTrades` has `limit` max 1000.
- `userTrades` time windows cannot be longer than 7 days.
- `fromId` cannot be sent together with `startTime` or `endTime`.
- HTTP 429 means rate limit exceeded.
- HTTP 418 means IP auto-ban after continuing to send requests after 429.
- HTTP 503 means execution status is unknown and must not be treated as a definite
  failure for trade operations.
- Response headers include `X-MBX-USED-WEIGHT-*` and order responses include
  `X-MBX-ORDER-COUNT-*`.
- User stream payloads are not guaranteed to be in order during heavy periods.
- USDT perpetual fees are maker 0.0, taker 0.0004.
- USD1 perpetual fees are maker 0.0, taker 0.00005.

## Priority Overview

Fix these before doing anything that expands the bot beyond the current narrow setup:

1. PnL/fill pagination and 7-day chunking.
2. Websocket private-state correctness and liveness.
3. REST error classification, backoff, and decoder robustness.
4. Balance field canonicalization.
5. Periodic REST reconciliation.

Fix these before multi-symbol plus shorts:

1. Reconnect overlap race.
2. Public websocket symbol-set changes and stream caps.
3. Bounded trade-history fan-out.
4. Leverage bracket readback.
5. Break-even close fill attribution.
6. Reduce-only dust handling.

Backtest/optimization correctness should also be fixed early because it affects current
strategy decisions:

1. Aster maker/taker fee defaults.
2. USD1 stable collateral recognition.

## Phase 1: PnL and Fill Backfill Correctness

Findings covered: H1, related fill-events low item.

Primary files:

- `src/exchanges/aster_rest.py`
- `src/exchanges/aster.py`
- `src/fill_events_manager.py`
- `tests/test_aster.py`
- `tests/test_fill_events_manager.py`

### Problem

The current code sends `startTime`, `endTime`, and `limit` directly to
`/fapi/v3/userTrades`. Cold start can request about 30 days of data with
`endTime=None`, which violates Aster's 7-day window limit. Even valid windows can return
1000 rows and silently truncate older fills if no further pagination happens.

This affects:

- `AsterRestClient.fetch_user_trades()`
- `AsterBot.fetch_pnls()`
- `AsterBot.fetch_fill_events()`
- `AsterFetcher.fetch()`
- order enrichment through `fetch_all_orders()`, which has the same 7-day window
  constraint for historical order queries.

### Implementation Plan

1. Keep `AsterRestClient.fetch_user_trades()` as the low-level single-request method.
   It should remain a direct wrapper for one API call.

2. Add a high-level range helper, for example:

   ```python
   async def fetch_user_trades_range(
       self,
       symbol: str,
       start_time: Optional[int] = None,
       end_time: Optional[int] = None,
       limit: int = 1000,
   ) -> list[dict[str, Any]]:
   ```

3. If `end_time is None`, default it to exchange time:

   - Prefer `fetch_time()` if available and reliable.
   - Fall back to local `utc_ms()` equivalent if exchange time fetch fails.
   - Log the fallback once, not on every symbol.

4. Build windows shorter than 7 days. Use a small safety margin:

   ```text
   window_ms = int(7 * 24 * 60 * 60 * 1000 * 0.999)
   ```

5. For each time window:

   - call low-level `fetch_user_trades(symbol, start_time=cursor, end_time=window_end, limit=1000)`;
   - deduplicate by `(raw_symbol, id/tradeId)`;
   - if returned row count is less than `limit`, advance to `window_end + 1`;
   - if row count equals `limit`, advance to `last_trade_time + 1`.

6. Protect against infinite loops:

   - track the previous request tuple;
   - if `cursor` does not advance, break and log a warning;
   - if the last returned trade timestamp is equal to the current cursor and the
     batch is full, use a same-timestamp escape hatch.

7. Same-timestamp escape hatch:

   Current Aster docs say `fromId` cannot be combined with time parameters. Do not
   use `fromId` in the normal paginated time-window path. If a window returns 1000
   rows all at the same timestamp, make a separate `fromId` query without
   `startTime/endTime`, then locally filter by `[original_window_start, window_end]`.
   This case should be rare and must have a max-iteration guard.

8. Add a similar high-level range helper for `fetch_all_orders()`:

   - Keep low-level `fetch_all_orders()` direct.
   - Add `fetch_all_orders_range()` for time-window calls.
   - For enrichment by `order_id`, keep the current direct `orderId` query path.

9. Update `AsterBot.fetch_pnls()`:

   - use `fetch_user_trades_range()` when a time range is requested;
   - preserve current normalization output;
   - sort by timestamp;
   - deduplicate by normalized PnL id;
   - use bounded concurrency or sequential calls, not unbounded task creation.

10. Update `AsterBot.fetch_fill_events()`:

    - use the same range helper;
    - continue merging `_ws_fill_events_cache`;
    - keep order enrichment for missing `clientOrderId`;
    - deduplicate by fill event id.

11. Update `AsterFetcher.fetch()`:

    - use the new range helper;
    - reuse one position-side inference path if possible;
    - keep `on_batch` semantics unchanged.

### Tests

Add tests for:

- 30-day cold-start range is split into valid windows.
- `end_time=None` becomes mocked exchange time.
- A full 1000-row batch advances cursor to `last_trade_time + 1`.
- Duplicate trades across overlapping windows are returned once.
- A no-progress API response logs and exits instead of looping.
- `fetch_pnls()` preserves existing output format and sort order.
- `fetch_fill_events()` merges REST trades and WS fill cache.
- `AsterFetcher.fetch()` chunks like BinanceFetcher.

### Acceptance Criteria

- No `userTrades` call sends a time span over 7 days.
- Cold start with `pnls_max_lookback_days=30` produces multiple valid API calls.
- A symbol with more than 1000 trades in the lookback is fully backfilled unless the
  same-millisecond pathological guard is hit, in which case the log explains the
  limitation.
- Existing PnL cache behavior remains compatible.

## Phase 2: REST Error Classification, Backoff, and Decoder Robustness

Findings covered: H2, H4, error-code low item.

Primary files:

- `src/exchanges/aster_rest.py`
- `src/exchanges/aster.py`
- `tests/test_aster.py`
- `tests/test_ccxt_retry_policy.py` if shared retry behavior is relevant.

### Problem

`_extract_error_details()` can throw while decoding bad error bodies because
`_safe_int(..., default=None)` currently attempts `int(None)`.

The REST client also raises plain `AsterAPIError` for rate limits and transient
service errors. Core Passivbot code catches ccxt `RateLimitExceeded` and
`NetworkError`, so Aster bypasses the intended retry/telemetry branches and can burn
the generic restart budget during a rate-limit or ban window.

### Implementation Plan

1. Fix `_safe_int()`:

   ```python
   def _safe_int(value: Any, default: Optional[int] = 0) -> Optional[int]:
       if value in (None, ""):
           return default
       try:
           return int(float(value))
       except (TypeError, ValueError):
           return default
   ```

   If changing the return type is too broad, add a dedicated `_maybe_int()` helper
   for error-code extraction.

2. Add robust payload decoding:

   - JSON object with null code.
   - JSON object with blank code.
   - JSON object with non-numeric code.
   - JSON list.
   - text/html or WAF body.
   - empty body.

3. Import ccxt errors in `aster_rest.py`:

   ```python
   from ccxt.base.errors import NetworkError, RateLimitExceeded
   ```

4. Add a classifier function:

   ```python
   def _classify_aster_error(status: int, code: Optional[int], path: str, message: str) -> type[Exception]:
   ```

   Proposed mappings:

   - HTTP 429 -> `RateLimitExceeded`
   - HTTP 418 -> `RateLimitExceeded`
   - code `-4225` nonce expired -> `RateLimitExceeded` or a retriable nonce error
   - HTTP 500, 502, 504 -> `NetworkError`
   - HTTP 503 -> special handling; see next item
   - timeout / connection errors -> `NetworkError`
   - code `-1022` signature -> fail-fast `AsterAPIError`
   - codes `-4061`, `-4062` position-side/reduce-only mismatch -> fail-fast
     `AsterAPIError`
   - code `-2011` unknown order remains handled by cancel path.

5. Treat HTTP 503 carefully:

   - For idempotent reads, raise `NetworkError` and let caller retry next cycle.
   - For order placement/cancel endpoints, do not immediately assume failure.
   - If a `newClientOrderId` or `orderId` is present, query order status before
     allowing a retry.
   - If status cannot be resolved, return/raise a distinct "unknown execution status"
     error that the order path treats as non-restart-budget, non-blind-resubmit.

6. Add a lightweight REST rate limiter:

   - Keep it inside `AsterRestClient`.
   - Maintain route weights for known endpoints.
   - Track latest `X-MBX-USED-WEIGHT-1m` and `X-MBX-ORDER-COUNT-1m` values.
   - Sleep before sending if projected usage approaches 85-90% of limits.
   - Back off exponentially with jitter after 429/418.
   - Respect `Retry-After` if present, but do not depend on it.

7. Ensure all raw aiohttp/asyncio transport exceptions are wrapped:

   - `aiohttp.ClientError`
   - `asyncio.TimeoutError`
   - server disconnects

8. Preserve fallback-path behavior:

   `_request_json_with_fallback()` should not try every fallback path for errors that
   are clearly rate-limit, ban, signature, nonce, or trade-status unknown errors.

### Tests

Add tests for:

- `_extract_error_details({"code": None})` returns `(None, msg)` without throwing.
- HTTP 429 raises `RateLimitExceeded`.
- HTTP 418 raises `RateLimitExceeded`.
- HTTP 503 read raises `NetworkError`.
- HTTP 503 order path attempts order-status readback.
- aiohttp timeout raises `NetworkError`.
- Signature/config errors do not map to `RateLimitExceeded`.
- `_request_json_with_fallback()` does not hide rate-limit errors by falling through to
  another path.

### Acceptance Criteria

- Aster rate-limit and transient errors enter existing core retry/telemetry branches.
- Bad gateway/WAF bodies never crash error decoding.
- Rate-limit periods do not consume the generic 10-errors/hour restart budget.
- Order-path HTTP 503 cannot cause blind duplicate resubmission.

## Phase 3: Private Websocket State Correctness and Liveness

Findings covered: H3, M2.

Primary files:

- `src/exchanges/aster.py`
- `src/exchanges/aster_ws.py`
- `tests/test_aster.py`

### Problem

`_handle_private_ws_message()` currently has a coarse high-water mark keyed only by
event type. That can drop a new `ORDER_TRADE_UPDATE` or `ACCOUNT_UPDATE` for a
different logical entity if it arrives with a slightly lower event time than another
message of the same type.

Private websocket staleness is disabled by default, and the bot-level watchdog uses a
shared `_ws_last_message_ms` updated by both private and public streams. A live public
bookTicker stream can therefore mask a dead private user stream.

### Implementation Plan

1. Remove the coarse guard:

   - delete or stop using `_ws_private_event_times[event_type]`;
   - do not return early only because an event has a lower `E` than a different event.

2. Keep fine-grained order event ordering:

   - `ORDER_TRADE_UPDATE` should continue using `_ws_order_event_times[order_id]`;
   - consider keying by `(raw_symbol, order_id)` to avoid theoretical cross-symbol
     order id collision.

3. Add fine-grained account update ordering only if necessary:

   - balance rows keyed by asset;
   - position rows keyed by `(symbol, position_side)`;
   - do not drop an entire `ACCOUNT_UPDATE` because one row is older.

4. For `FUNDING_FEE` and balance-only deltas:

   - apply balance rows if present;
   - never require a position row for a balance update;
   - ensure `handle_balance_update()` fires when balance changes.

5. Split liveness clocks:

   - keep `_ws_private_last_message_ms`;
   - keep `_ws_public_last_message_ms`;
   - leave `_ws_last_message_ms` only if core still needs a combined field.

6. Set finite private stale detection:

   - default `private_stale_seconds` should be 120 or 180 seconds;
   - the websocket manager already has private staleness logic, but it is disabled by
     default.

7. Update tests that expect `private_stale_seconds is None`.

8. On private reconnect:

   - continue invalidating private caches;
   - continue REST reconciliation;
   - record reconnect reason and stream mode.

### Tests

Add tests for:

- Two `ORDER_TRADE_UPDATE` events for different orders arrive out of event-time order;
  both are processed.
- An `ACCOUNT_UPDATE` `FUNDING_FEE` with lower `E` than a prior order update still
  updates balance.
- Per-order stale update is still ignored for the same order id.
- Private stale timeout triggers even while public messages are flowing.
- Public-only message does not refresh private liveness.

### Acceptance Criteria

- Legitimate out-of-order private events for different entities are not dropped.
- Balance-only funding/account deltas cannot silently diverge due to the old type-level
  guard.
- A dead private stream is detected without relying on public stream activity.

## Phase 4: Websocket Reconnect and Public Subscription Scaling

Findings covered: M9, M10, combined stream cap low item.

Primary files:

- `src/exchanges/aster_ws.py`
- `src/exchanges/aster.py`
- `src/passivbot.py`
- `tests/test_aster.py`

### Problem

The bot watchdog cancels `watch_orders`, sleeps 0.5 seconds, and starts a new
`watch_orders()` task without awaiting the old task. The old websocket loop can still
close shared websocket fields in `finally`, potentially closing a new socket that was
just created.

The public websocket reads `symbols_provider()` once per connection. Newly activated
symbols do not get bookTicker subscriptions until reconnect. Combined stream
subscriptions also need a stream-count cap for large symbol sets.

### Implementation Plan

1. Add an explicit `stop()` or strengthen `close()` in `AsterWebsocketManager`:

   - set the stop event;
   - close private/public websocket instances;
   - wait for run-loop tasks to exit if the manager owns them.

2. In `Passivbot` watchdog restart path:

   - cancel the old `watch_orders` task;
   - await it with a bounded timeout;
   - call `ws_manager.close()` for connectors that expose it;
   - only then create the new `watch_orders()` task.

3. In websocket manager loops:

   - store websocket object in a local variable after connect;
   - in `finally`, close only that local object;
   - clear `self._private_ws` or `self._public_ws` only if it is still the same object.

4. Detect public symbol set changes:

   - inside `_run_public_loop`, periodically call `symbols_provider()`;
   - compare normalized sorted set to the subscribed set;
   - reconnect public stream when the set changes.

5. Enforce public stream cap:

   - Aster/Binance-style combined streams commonly cap at about 200 streams per
     connection;
   - split public connections into chunks of <=200 streams, or cap with warning until
     multi-connection support is implemented.

6. Ensure reconnecting public stream does not restart private stream unless necessary.

### Tests

Add tests for:

- Old websocket loop closing late does not close a newer websocket object.
- Watchdog restart awaits old task.
- Public symbol-set change triggers reconnect.
- Empty symbol list waits and retries.
- 201 symbols split into multiple stream URLs or logs/caps intentionally.

### Acceptance Criteria

- No reconnect storm caused by old task cleanup closing new sockets.
- Newly activated symbols receive public ticker data promptly.
- Multi-symbol stream count does not exceed documented/practical limits.

## Phase 5: Balance Field Canonicalization

Findings covered: M3, M4, USD1 low item.

Primary files:

- `src/exchanges/aster.py`
- `src/exchanges/aster_rest.py`
- `tests/test_aster.py`

### Problem

Balance field selection currently uses `or` chains. The JSON string `"0"` is truthy,
so a zero cross-wallet field can shadow a nonzero wallet field. REST and WS paths also
use opposite field priorities in places, and WS multi-asset logic does not apply the
same `marginAvailable` filter as REST.

### Implementation Plan

1. Create one helper for "first present" field selection:

   ```python
   def _first_present(row: dict[str, Any], *fields: str) -> Any:
       for field in fields:
           value = row.get(field)
           if value not in (None, ""):
               return value
       return None
   ```

2. Decide and document the canonical priority:

   Preferred policy for Passivbot wallet balance:

   - single asset account totals:
     1. `totalCrossWalletBalance`
     2. `totalWalletBalance`
   - per-asset rows:
     1. `crossWalletBalance` / `cw`
     2. `walletBalance` / `wb`

   If the desired sizing base is total wallet rather than cross collateral, reverse
   the per-asset order, but use it consistently in REST and WS.

3. Implement one shared balance extraction helper for REST and WS-compatible rows.

4. Apply `marginAvailable` consistently:

   - REST multi-asset already filters it;
   - WS merged asset cache should also skip rows with `marginAvailable=false`;
   - if WS row lacks `marginAvailable`, preserve previous cached value if available,
     defaulting to true only when no value is known.

5. Add `USD1` to the Aster stable set:

   - `ASTER_STABLE_ASSETS = {"USDT", "USDC", "USDF", "USD1"}`
   - use the same set in `AsterBot` instead of hard-coded `{"USDT", "USDC", "USDF"}`.

6. Preserve uPnL exclusion:

   Do not use `totalMarginBalance`, `marginBalance`, `availableBalance`, or position
   uPnL for Passivbot `balance`.

### Tests

Add tests for:

- `"crossWalletBalance": "0"` and `"walletBalance": "42"` follows the documented
  canonical policy.
- REST and WS produce identical balance for equivalent rows.
- WS multi-asset skips non-marginable stable rows.
- WS partial row preserves prior `marginAvailable`.
- USD1 symbols are parsed as linear stable-margined symbols.

### Acceptance Criteria

- Balance cannot flip between REST and WS due to field-priority mismatch.
- String `"0"` is handled as a valid numeric value.
- Multi-asset balance uses the same stable/margin filters everywhere.

## Phase 6: Periodic REST Reconciliation

Findings covered: M1, balance/position snapshot skew low item.

Primary files:

- `src/exchanges/aster.py`
- `tests/test_aster.py`

### Problem

The private state cache is refreshed on WS updates and REST fallback, but a busy stream
can keep the cache fresh forever. If a position-open or position-close delta is missed,
the bot may keep a phantom position or miss an unmanaged real position until a quiet
period or websocket reconnect.

### Implementation Plan

1. Add fields:

   ```python
   self._last_private_reconcile_s = 0.0
   self._private_reconcile_interval_s = 30.0  # or configurable, 30-60s
   self._private_reconcile_lock = asyncio.Lock()
   ```

2. Add helper:

   ```python
   async def _maybe_periodic_private_reconcile(self, *, force: bool = False) -> None:
   ```

3. Reconcile using REST full snapshots:

   - `fetch_account()`
   - `fetch_position_risk()`
   - `fetch_open_orders()`

4. Positions from REST must full-replace `_ws_positions_cache`.

5. Open orders from REST must full-replace `_ws_open_orders_cache`.

6. Balance should be recomputed from the same account snapshot to avoid unnecessary
   extra balance/account calls and timestamp skew.

7. Call the helper from a regular live-loop path, ideally near existing state updates:

   - before position-dependent order generation;
   - or inside `fetch_positions()` when interval elapsed, regardless of WS cache age.

8. Make the interval configurable later if needed, but start with a conservative
   constant to avoid config churn.

### Tests

Add tests for:

- Missed close delta: phantom WS position is removed after timed REST reconcile.
- Missed open delta: REST position appears even while WS cache is still fresh.
- Reconcile lock prevents concurrent duplicate REST calls.
- Reconcile failure logs warning and does not wipe existing cache.

### Acceptance Criteria

- Busy private WS traffic cannot indefinitely postpone a REST position snapshot.
- Missed private deltas self-heal without requiring reconnect.
- Reconcile does not introduce balance/uPnL double counting.

## Phase 7: Order Semantics, Dust, and Fill Attribution

Findings covered: M5, M6, part of low DRY item.

Primary files:

- `src/exchanges/aster.py`
- `src/fill_events_manager.py`
- `tests/test_aster.py`
- `tests/test_fill_events_manager.py`

### Problem

Reduce-only orders below `minQty` are skipped. If Aster accepts reduce-only dust
closes below the normal lot minimum, the bot should allow them. If Aster rejects them,
the bot should surface an explicit unclosable-dust state instead of silently skipping
forever.

REST `userTrades` does not include `reduceOnly`, so a break-even reduce-only close can
be misclassified as an opening trade of the opposite side when realized PnL is exactly
zero.

### Implementation Plan

1. Confirm reduce-only dust behavior:

   - use testnet if available;
   - otherwise use a dry-run/smoke tool with explicit user confirmation before any
     live order;
   - check whether Aster accepts reduce-only closes below `LOT_SIZE.minQty`.

2. If accepted:

   - exempt reduce-only orders from `min_qty` validation;
   - keep rounding/clamping to current position size before validation;
   - log a concise info message when sending a dust close.

3. If not accepted:

   - keep min_qty validation;
   - add a clear warning category: `reduce-only dust below exchange min_qty cannot be closed`;
   - avoid repeated noisy logs every loop by throttling per `(symbol, position_side)`.

4. Enrich order detail cache:

   Current cache stores `(client_order_id, pb_order_type)`. Extend it to include:

   - `reduceOnly`
   - `positionSide`
   - raw side if needed

5. Update `_get_order_details_for_trade()` and `AsterFetcher._get_order_details()`:

   - fetch `allOrders` by `orderId`;
   - cache reduce-only metadata;
   - expose metadata to fill normalization.

6. Reuse one position-side inference implementation:

   - make `_infer_position_side()` the single source of truth;
   - let AsterFetcher call equivalent shared logic or import a small pure helper;
   - remove duplicated open/close heuristic in `AsterFetcher._normalize_position_side()`.

7. For REST break-even close:

   - if `positionSide` is `BOTH`, realized PnL is 0, and enriched order says
     `reduceOnly=True`, infer close side from order side:
     - sell reduce-only close -> long
     - buy reduce-only close -> short

### Tests

Add tests for:

- reduce-only below min notional still allowed.
- reduce-only below min qty follows the confirmed Aster behavior.
- break-even REST close with enriched `reduceOnly=True` is classified as close.
- AsterBot and AsterFetcher agree for open, profitable close, losing close, and
  break-even reduce-only close.

### Acceptance Criteria

- Dust behavior is intentional and visible.
- Break-even closes do not pollute `self.pnls` or trailing position-change logic.
- Aster fill inference has one implementation path.

## Phase 8: Leverage Brackets and Market Metadata

Findings covered: M8.

Primary files:

- `src/exchanges/aster_rest.py`
- `src/exchanges/aster.py`
- `tests/test_aster.py`

### Problem

`exchangeInfo` does not reliably carry `maxLeverage`, so production `max_leverage` can
be 0 for every symbol. The current unit fixture includes fake `maxLeverage`, which
makes tests pass while production safety cap behavior is inert.

### Implementation Plan

1. Add REST method:

   ```python
   async def fetch_leverage_brackets(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
   ```

   Endpoint: `/fapi/v3/leverageBracket`.

2. Normalize response:

   - response can be a list or a dict if symbol is sent;
   - for each symbol, read max first-bracket `initialLeverage`;
   - optionally store all brackets for future notional-aware leverage checks.

3. During market initialization or `set_market_specific_settings()`:

   - populate `self.max_leverage[symbol]` from brackets when exchangeInfo lacks it;
   - if bracket fetch fails, keep 0 and rely on exchange rejection, but log once.

4. Update tests:

   - remove fake `maxLeverage` from `SAMPLE_EXCHANGE_INFO`;
   - add leverage bracket fixture;
   - assert config leverage is clamped after bracket fetch.

5. Consider notional-aware cap later:

   For now, max initial leverage from the first bracket is sufficient to restore the
   currently intended cap behavior. More precise notional-aware leverage can be a later
   improvement.

### Tests

Add tests for:

- exchangeInfo without `maxLeverage` produces 0 before bracket enrichment.
- bracket response populates `max_leverage`.
- update exchange config clamps leverage to bracket value.
- bracket fetch failure does not crash startup.

### Acceptance Criteria

- Production leverage cap is no longer inert.
- Fixtures reflect real Aster exchangeInfo shape.

## Phase 9: Backtest and Optimization Fee Fidelity

Findings covered: M7.

Primary files:

- `src/exchanges/aster_rest.py`
- `src/hlcv_preparation.py`
- `tests/test_aster.py`
- `tests/test_backtest_maker_fee_override.py`

### Problem

Aster `exchangeInfo` does not reliably provide fee fields, so translation falls back to
Binance-like defaults. For maker-heavy grids, that biases backtests and optimization.

### Implementation Plan

1. Add Aster fee defaults:

   - USDT perpetual:
     - maker `0.0`
     - taker `0.0004`
   - USD1 perpetual:
     - maker `0.0`
     - taker `0.00005`

2. Update `translate_aster_symbol_info()`:

   - if explicit fee fields are present, use them;
   - otherwise choose defaults by quote/settle asset.

3. Update `hlcv_preparation.py`:

   Add an `elif self.exchange == "aster"` branch setting maker/taker defaults.

4. Optional live/account-specific improvement:

   - add `fetch_commission_rate(symbol)`;
   - use it for live display or cache if credentials are available;
   - do not block backtests on private fee lookup.

5. Respect `maker_fee_override`:

   Existing override behavior should remain higher priority than exchange defaults.

### Tests

Add tests for:

- Aster USDT symbol defaults to maker 0.0, taker 0.0004.
- Aster USD1 symbol defaults to maker 0.0, taker 0.00005.
- Explicit fee fields override defaults.
- Backtest maker fee override still wins.

### Acceptance Criteria

- Aster backtests no longer assume Binance maker fees.
- Current optimization numbers use Aster-specific defaults unless explicitly
  overridden.

## Phase 10: Low-Risk Hardening Items

Findings covered: confirmed low/info items.

Primary files:

- `src/exchanges/aster_rest.py`
- `src/exchanges/aster.py`
- `src/fill_events_manager.py`
- `src/passivbot.py`
- tests as appropriate.

### Items

1. Bound per-symbol userTrades fan-out:

   - avoid creating tasks for every approved coin at once;
   - use a small semaphore or sequential loop;
   - use `asyncio.gather(..., return_exceptions=True)` if parallelized;
   - never orphan tasks on first failure.

2. Cap klines limit:

   - in `fetch_klines()`, set `limit=min(int(limit or 1500), 1500)`.

3. Prune websocket order event times:

   - cap `_ws_order_event_times` by size or TTL;
   - prune when inserting a new event.

4. Prune order detail cache:

   - cap `_aster_order_detail_cache` by size or TTL;
   - store timestamp with cached values.

5. Add USD1 to stable assets:

   This is also part of Phase 5, but it is simple enough to land earlier if useful.

6. Remove or throttle per-fill divergence snapshots:

   Current `force=True` in the WS fill path can do synchronous deep copies on every
   fill. Replace with normal throttled capture unless actively debugging.

7. Signed body includes non-spec `recvWindow`/`timestamp`:

   - keep current behavior if production depends on it;
   - add a compatibility note and live smoke test;
   - consider making it configurable only after confirming Aster no longer needs it.

8. Leverage/margin-type readback:

   - after setting leverage/margin type, optionally read back when the API response is
     ambiguous;
   - keep swallowed "already set" convention but improve logging.

9. Dead `cca.fetch_tickers()` path:

   - leave if truly unreachable/commented;
   - or add method alias to avoid future AttributeError.

10. ListenKeyExpired:

    - ensure the manager recovery path is the only recovery path;
    - bot-level handler can remain log-only if tests prove manager re-raises and
      reconnects.

### Acceptance Criteria

- Low hardening items do not change trading behavior unexpectedly.
- Hot-path memory use remains bounded over multi-week runs.
- Debug features do not run hot in production unless explicitly enabled.

## Live Smoke Tests

Add or update tools under `src/tools/` for controlled validation.

Required non-order smoke tests:

1. Signed account request:

   - `GET /fapi/v3/account` or equivalent configured account endpoint.
   - Confirms current signing construction still authenticates.

2. User trades range:

   - fetch a 1-hour range for one symbol;
   - fetch a 10-day range and assert helper splits it.

3. Leverage brackets:

   - fetch `/fapi/v3/leverageBracket`;
   - print normalized max leverage for one symbol.

4. Commission rate:

   - fetch `/fapi/v3/commissionRate` for one symbol if endpoint is available with
     credentials.

5. Private websocket probe:

   - open listen key;
   - verify keepalive;
   - verify private stale detection does not depend on public stream.

Optional order smoke tests, only with explicit user approval:

1. Place a tiny post-only order far from touch.
2. Confirm order appears by websocket and REST.
3. Cancel it.
4. Confirm cancel appears by websocket and REST.
5. If testing dust behavior, use a controlled testnet or intentionally tiny residual
   setup and document risk before any live action.

## Rollout Plan

### Stage 0: Unit Tests Only

Run targeted tests:

```bash
pytest tests/test_aster.py tests/test_fill_events_manager.py tests/test_backtest_maker_fee_override.py
```

Then run broader related tests:

```bash
pytest tests/test_ccxt_retry_policy.py tests/test_fill_events.py tests/test_hlcv_preparation.py
```

### Stage 1: Current HYPE-Only Config

Run the current narrow live configuration for at least 24 hours after Phases 1-5.

Extra logging to watch:

- REST request windows for `userTrades`.
- Rate-limit header samples.
- HTTP 429/418/503 classifications.
- Private websocket reconnect reasons.
- Periodic reconcile results.
- REST/WS balance deltas and field source.

Success criteria:

- No over-7-day userTrades request in logs.
- No repeated private stale reconnect storm.
- No unexplained balance flip between REST and WS.
- PnL cache initializes cleanly from empty cache.

### Stage 2: Small Multi-Symbol Pilot

Enable 3-5 symbols with existing conservative exposure.

Watch:

- public websocket subscriptions include all active symbols;
- ticker cache does not hide missing subscriptions;
- userTrades fan-out stays inside rate budget;
- periodic position reconcile catches all symbols.

### Stage 3: Shorts Pilot

Enable hedge-mode shorts only after:

- position mode readback is correct;
- order position-side params are tested;
- break-even close attribution is fixed;
- reduce-only dust behavior is understood.

### Stage 4: Larger Approved-Coin Pool

Only after Phases 1-10:

- increase approved coin list gradually;
- watch request weight;
- confirm public stream chunking;
- confirm memory caches stay bounded;
- confirm leverage caps are populated for all active symbols.

## Recommended PR Breakdown

1. `aster: chunk and paginate userTrades/allOrders`
2. `aster: classify REST errors and harden error parsing`
3. `aster: remove coarse private WS ordering guard`
4. `aster: separate private WS liveness and reconnect cleanly`
5. `aster: canonicalize balance fields and stable assets`
6. `aster: add periodic REST private-state reconcile`
7. `aster: add leverage bracket enrichment`
8. `aster: fix Aster backtest fee defaults`
9. `aster: improve reduce-only dust and break-even close attribution`
10. `aster: low-risk hardening and live smoke tools`

This order keeps the most correctness-critical issues first while avoiding a single
giant patch that is hard to verify.
