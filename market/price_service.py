"""PriceService: the adapter session/execution code calls for live prices.

Easy idea:
    Sits between market/rtds_hub.py's shared connections and everything
    that used to talk to RTDS directly: market/listeners.py's continuous
    current_price feed, and market/price_to_beat.py's anchor-price
    boundary capture. Bots/strategies never import market.rtds_hub --
    this is the only thing that does.

Flow this file sits in the middle of:
    Gamma/cache -> RTDS Hub -> PriceService -> session/execute_signal ->
    strategy result/executor

Fallback:
    get_anchor_price() asks the hub first; if that produces nothing (hub
    bug, no tick observed in the window at all), it falls back to calling
    market/price_to_beat.py::get_price_to_beat_from_rtds directly -- the
    exact standalone-connection behavior every window boundary already
    relied on before this file existed -- so boundary-prep keeps its
    existing guarantee of eventually returning a price even if the shared
    hub misbehaves. That fallback is a brand-new connection opened right
    at the boundary rather than the hub's already-warm one, so it's more
    exposed to landing on a tick that isn't actually at target_start_ts --
    every fallback use logs how far off (in ms) the tick it got actually
    was, so that's visible instead of silently trusting an imprecise
    anchor.

Safety:
    Neither path is allowed to hand back a tick that merely exists but
    landed nowhere near target_start_ts -- max_anchor_distance_ms rejects
    it (raising UnsafeAnchorError) instead of quietly returning a stale or
    early price a strategy/outcome_catalog would then treat as this
    window's real boundary value. Callers (bot/session/prepare.py, via
    bot/runner.py) already treat any exception from get_anchor_price as
    "this session couldn't be prepared, retry" without touching strategy
    state, so raising here is exactly as safe as the pre-existing "no tick
    observed at all" failure -- it does not need its own special handling.

Diagnostics:
    Every attempt logs anchor_request (what this feed's buffer/latest tick
    looked like right before waiting) and either anchor_result (what was
    chosen, and whether it came from the buffer, a live tick, or the
    fallback) or anchor_failed (why not) -- enough to tell, after the
    fact, whether a missed anchor was a genuine network/RTDS quiet period
    or ticks arriving but our own code failing to use them. Debug-log
    only (logs/debug.log); logs/trades.log keeps just the curated
    anchor_captured line bot/session/prepare.py already writes.

market/gamma.py (slugs/outcomes/end times/token ids) and
market/price_to_beat.py::get_price_to_beat (the REST openPrice lookup for
joining a session already in progress) are untouched -- neither is RTDS,
so neither belongs behind this adapter.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal

from configs.market_config import MarketConfig
from market.listeners import ListenerConfig
from market.price_to_beat import get_price_to_beat_from_rtds
from market.rtds_hub import AnchorUnavailableError, RTDSHub, SymbolFeed

logger = logging.getLogger(__name__)

# Starting point for how far (in either direction) a tick may land from
# target_start_ts and still be trusted as this window's anchor. Anything
# farther is rejected outright (UnsafeAnchorError) rather than fed into a
# strategy or trading/outcome_catalog as if it were precise.
DEFAULT_MAX_ANCHOR_DISTANCE_MS = 3000

# How close (in ms) a tick has to land to target_start_ts before
# get_anchor_price() stops waiting out the rest of grace_seconds and
# returns it immediately. Chosen well inside grace_seconds itself so it
# only ever shortens the wait, never lengthens it -- see
# market/rtds_hub.py::SymbolFeed.wait_for_price_near.
DEFAULT_EARLY_EXIT_EPSILON_MS = 250


class UnsafeAnchorError(RuntimeError):
    """Raised when a tick was found but landed farther than
    max_anchor_distance_ms from target_start_ts -- callers must treat this
    exactly like "no anchor available", not trade/record on it.
    """


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _log_anchor_event(level: int, event: str, **fields: object) -> None:
    """One structured debug-log line per anchor-capture milestone. bot_id
    is not included as an explicit field here -- every handler already
    stamps record.bot_id from logging_setup.py::CURRENT_BOT_ID (a
    ContextVar asyncio propagates into this call automatically) and prints
    it as a [bot_id] tag, so it's already visible on this line without
    market/ needing to import anything from bot/.
    """
    rendered = " ".join(f"{key}={value}" for key, value in fields.items())
    logger.log(level, "%s %s", event, rendered)


class PriceService:
    """Constructed once per process (see bot/supervisor.py) and threaded
    down through bot/runner.py -> bot/session/run.py + bot/session/
    prepare.py, the same way trading/funds's BalanceService/
    TradingSlotArbiter are already shared across every bot.
    """

    def __init__(
        self,
        hub: RTDSHub,
        listener_config: ListenerConfig | None = None,
    ) -> None:
        self._hub = hub
        self._listener_config = listener_config or ListenerConfig()

    async def subscribe_current_price(self, config: MarketConfig) -> SymbolFeed:
        """Thin passthrough to the hub -- exists so callers only ever
        import market.price_service, never market.rtds_hub directly.
        Caller owns the returned SymbolFeed and must call its
        unsubscribe() once done (see market/listeners.py::
        start_market_listeners).
        """
        return await self._hub.subscribe(config)

    async def get_anchor_price(
        self,
        config: MarketConfig,
        target_start_ts: int,
        grace_seconds: int = 3,
        max_anchor_distance_ms: int = DEFAULT_MAX_ANCHOR_DISTANCE_MS,
        early_exit_epsilon_ms: int | None = DEFAULT_EARLY_EXIT_EPSILON_MS,
    ) -> tuple[Decimal, int]:
        """The anchor price for one window boundary -- replaces the direct
        get_price_to_beat_from_rtds() call bot/session/prepare.py used to
        make. Subscribing to the hub here (rather than requiring the
        caller to already hold a SymbolFeed) lets a one-shot boundary
        capture reuse a connection some other bot's continuous current-
        price subscription already has open for the same symbol.

        Raises UnsafeAnchorError (hub or fallback tick landed farther than
        max_anchor_distance_ms from target_start_ts) or whatever the
        fallback itself raises if it also fails -- both are ordinary
        exceptions callers already treat as "couldn't prepare this
        session, retry" (see bot/runner.py), so neither needs special
        handling on top of that.
        """
        target_ms = target_start_ts * 1000
        feed = await self._hub.subscribe(config)
        try:
            self._log_anchor_request(config, target_start_ts, feed)
            try:
                price, anchor_ts = await self._get_anchor_price_inner(
                    feed, config, target_start_ts, target_ms, grace_seconds,
                    max_anchor_distance_ms, early_exit_epsilon_ms,
                )
            except Exception as exc:
                _log_anchor_event(
                    logging.WARNING,
                    "anchor_failed",
                    market_key=config.key,
                    rtds_symbol=config.rtds_symbol,
                    target_start_ts=target_start_ts,
                    reason=f"{type(exc).__name__}: {exc}",
                    last_tick_ts=(feed.latest()[1] if feed.latest() else None),
                    last_tick_age_ms=self._tick_age_ms(feed),
                    buffer_size=feed.buffer_size,
                )
                raise
            return price, anchor_ts
        finally:
            await feed.unsubscribe()

    async def _get_anchor_price_inner(
        self,
        feed: SymbolFeed,
        config: MarketConfig,
        target_start_ts: int,
        target_ms: int,
        grace_seconds: int,
        max_anchor_distance_ms: int,
        early_exit_epsilon_ms: int | None = None,
    ) -> tuple[Decimal, int]:
        try:
            capture = await feed.wait_for_price_near(
                target_ms, grace_seconds, early_exit_epsilon_ms=early_exit_epsilon_ms
            )
        except AnchorUnavailableError:
            logger.warning(
                "PriceService: hub produced no anchor price for %s at %s; "
                "falling back to a standalone RTDS connection",
                config.key,
                target_start_ts,
            )
            price, anchor_ts = await get_price_to_beat_from_rtds(
                config, self._listener_config, target_start_ts, grace_seconds
            )
            offset_ms = anchor_ts - target_ms
            self._log_fallback_offset(config, target_start_ts, anchor_ts)
            _log_anchor_event(
                logging.INFO,
                "anchor_result",
                market_key=config.key,
                rtds_symbol=config.rtds_symbol,
                target_start_ts=target_start_ts,
                source="fallback",
                price=price,
                tick_ts=anchor_ts,
                offset_ms=offset_ms,
                ticks_seen_during_wait=None,
            )
            self._reject_if_unsafe(
                config, target_start_ts, offset_ms, max_anchor_distance_ms, "fallback"
            )
            return price, anchor_ts

        _log_anchor_event(
            logging.INFO,
            "anchor_result",
            market_key=config.key,
            rtds_symbol=config.rtds_symbol,
            target_start_ts=target_start_ts,
            source=capture.source,
            price=capture.price,
            tick_ts=capture.timestamp_ms,
            offset_ms=capture.offset_ms,
            ticks_seen_during_wait=capture.ticks_seen_during_wait,
        )
        self._reject_if_unsafe(
            config, target_start_ts, capture.offset_ms, max_anchor_distance_ms,
            capture.source,
        )
        return capture.price, capture.timestamp_ms

    @staticmethod
    def _tick_age_ms(feed: SymbolFeed) -> int | None:
        latest = feed.latest()
        if latest is None:
            return None
        return _now_ms() - latest[1]

    @staticmethod
    def _log_anchor_request(
        config: MarketConfig, target_start_ts: int, feed: SymbolFeed
    ) -> None:
        now_ms = _now_ms()
        latest = feed.latest()
        _log_anchor_event(
            logging.INFO,
            "anchor_request",
            market_key=config.key,
            rtds_symbol=config.rtds_symbol,
            target_start_ts=target_start_ts,
            tracking_started_at_ms=now_ms,
            latest_tick_ts=(latest[1] if latest else None),
            latest_tick_age_ms=(now_ms - latest[1] if latest else None),
            buffer_size=feed.buffer_size,
        )

    @staticmethod
    def _reject_if_unsafe(
        config: MarketConfig,
        target_start_ts: int,
        offset_ms: int,
        max_anchor_distance_ms: int,
        source: str,
    ) -> None:
        if abs(offset_ms) > max_anchor_distance_ms:
            raise UnsafeAnchorError(
                f"Anchor tick for {config.key} at {target_start_ts} landed "
                f"{offset_ms}ms from the window boundary (source={source}), "
                f"farther than the {max_anchor_distance_ms}ms safety limit"
            )

    @staticmethod
    def _log_fallback_offset(
        config: MarketConfig, target_start_ts: int, anchor_ts: int
    ) -> None:
        """The fallback is a fresh, one-shot connection opened right at
        the boundary rather than the hub's already-warm one -- more
        exposed to landing on a tick that isn't actually at
        target_start_ts (see get_price_to_beat_from_rtds's own closest-
        tick tracker). Always logged, even when the offset is 0, so "the
        fallback path was used at all" and "how precise it actually was"
        are both visible without having to guess from silence.
        """
        target_ms = target_start_ts * 1000
        offset_ms = anchor_ts - target_ms
        direction = "after" if offset_ms >= 0 else "before"
        logger.warning(
            "PriceService: fallback (unsafe, standalone-connection) anchor "
            "price for %s landed %sms %s the exact window start "
            "(target_ms=%s, actual_ms=%s)",
            config.key,
            abs(offset_ms),
            direction,
            target_ms,
            anchor_ts,
        )
