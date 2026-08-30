"""Chess: watches a "king" market's live price and buys a lagging "pawn"
market once the king breaks out.

The idea: several crypto Up/Down markets tend to move together, with BTC
usually leading. This strategy watches a configured king market (e.g.
btc-5m) purely as a signal -- it is never traded -- and, once the king's
live price on one side (Up or Down) crosses settings.x, checks its own
market (the "pawn", e.g. eth-5m -- this bot's own configured market_key)
on that same side. If the pawn hasn't caught up yet (its own price is
still settings.diff or more below x), the strategy buys the pawn there and
rests a take-profit/stop-loss bracket (trading/orders/bracket.py) around
the entry, the same mechanism strategies/nastradamus.py already uses.

Multiple pawns watching the same king is not one bot juggling several
markets -- it's several ordinary BotInstances (one per pawn), each running
this exact strategy with the same king_market_key, sharing one underlying
king price feed via market/market_book_hub.py::MarketBookHub. See
ARCHITECTURE.md's "Strategies are pluggable, live feeds are the plug"
section and trading/instances.py::chess_instances() for the king-first
authoring helper.
"""

from dataclasses import dataclass
from decimal import Decimal

from market.live_feeds import LiveFeed
from market.state import MarketSnapshot
from strategies.base import BaseStrategy
from strategies.result import BracketSpec, OrderIntent, StrategyResult
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.timeframes import parse_offset


@dataclass(frozen=True, slots=True)
class ChessSettings:
    # The market_key this strategy watches but never trades -- e.g.
    # "btc-5m". Must be a key in configs/market_config.py::MARKET_CONFIGS;
    # not validated here (strategies/ doesn't import configs/) -- an
    # unknown key surfaces later, the same way an unknown BotInstance.
    # market_key already does, via trading/instances.py::validate_instances.
    king_market_key: str

    # MM:SS elapsed-since-session-start bounds, same shape as trading/
    # timeframes.py::ActiveWindow -- this strategy's own peek window, not
    # the shared per-timeframe one (see strategies/nastradamus.py for the
    # same pattern and why it's kept separate).
    window_start: str
    window_end: str

    # Trigger threshold: once the king's live price on one side reaches
    # this, that side is "hot".
    x: Decimal

    # Minimum required gap: the pawn only qualifies as still lagging if its
    # own price on the hot side is <= x - diff.
    diff: Decimal

    # Take-profit / stop-loss offsets added to (resp. subtracted from) the
    # entry price for the resting exit leg(s) placed once the entry fills
    # (see trading/orders/bracket.py). Either or both may be None -- a
    # leg that's None is simply never placed (no take-profit, no stop-
    # loss, or neither -- in which case the entry has no bracket at all
    # and just rides to market resolution, same as a strategy that never
    # requests a bracket to begin with).
    take_profit_offset: Decimal | None
    stop_loss_offset: Decimal | None

    amount_usd: Decimal

    # How many entries this strategy will place per market window --
    # self-tracked (see ChessStrategy._entries_this_window below), not
    # wired into the shared trading/session_rules.py::max_trades_per_session
    # gate, which still applies on top and can't be bypassed per-bot.
    max_entries_per_session: int = 1

    def __post_init__(self) -> None:
        if not self.king_market_key:
            raise ValueError("king_market_key must not be empty")

        try:
            start_seconds = parse_offset(self.window_start)
            end_seconds = parse_offset(self.window_end)
        except (ValueError, AttributeError) as exc:
            raise ValueError(
                f"window_start/window_end must look like MM:SS: {exc}"
            ) from exc

        if start_seconds < 0 or end_seconds < 0:
            raise ValueError("window_start/window_end must not be negative")
        if end_seconds <= start_seconds:
            raise ValueError("window_end must be after window_start")

        decimal_fields = {
            "x": self.x,
            "diff": self.diff,
            "amount_usd": self.amount_usd,
        }
        for name, value in decimal_fields.items():
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal")
            if not value.is_finite():
                raise ValueError(f"{name} must be finite")

        optional_decimal_fields = {
            "take_profit_offset": self.take_profit_offset,
            "stop_loss_offset": self.stop_loss_offset,
        }
        for name, value in optional_decimal_fields.items():
            if value is None:
                continue
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal or None")
            if not value.is_finite():
                raise ValueError(f"{name} must be finite")
            if value <= 0:
                raise ValueError(f"{name} must be greater than 0")

        if not Decimal("0") < self.x < Decimal("1"):
            raise ValueError("x must be between 0 and 1")
        if self.diff <= 0:
            raise ValueError("diff must be greater than 0")
        if self.x - self.diff <= 0:
            raise ValueError("x - diff must be greater than 0")
        if self.amount_usd <= 0:
            raise ValueError("amount_usd must be greater than 0")
        if self.max_entries_per_session < 1:
            raise ValueError("max_entries_per_session must be at least 1")

    @property
    def window_start_seconds(self) -> int:
        return parse_offset(self.window_start)

    @property
    def window_end_seconds(self) -> int:
        return parse_offset(self.window_end)


class ChessStrategy(BaseStrategy):
    key = "chess"
    display_name = "Chess strategy"
    required_live_feeds = frozenset(
        {LiveFeed.PEER_MARKET_BOOK, LiveFeed.UP_BEST_ASK, LiveFeed.DOWN_BEST_ASK}
    )

    def __init__(self, settings: ChessSettings) -> None:
        self.settings = settings
        # Per-window entry count, self-tracked rather than read from
        # trading/session_state.py::SessionState (evaluate() only ever
        # sees a MarketSnapshot, never session state) -- reset whenever a
        # new market_slug shows up, since this strategy instance persists
        # across sessions (see strategies/base.py::BaseStrategy.
        # on_session_resolved's own docstring for the same pattern).
        self._last_seen_slug: str | None = None
        self._entries_this_window = 0

    @property
    def peer_market_keys(self) -> frozenset[str]:
        return frozenset({self.settings.king_market_key})

    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
        if market.market_slug != self._last_seen_slug:
            self._last_seen_slug = market.market_slug
            self._entries_this_window = 0

        elapsed_seconds = (market.captured_at_ms / 1000) - market.market_window_start
        if not (
            self.settings.window_start_seconds
            <= elapsed_seconds
            <= self.settings.window_end_seconds
        ):
            return StrategyResult(
                reason=(
                    f"Outside peek window ({self.settings.window_start}-"
                    f"{self.settings.window_end}); elapsed={elapsed_seconds:.0f}s"
                ),
                order=None,
            )

        if self._entries_this_window >= self.settings.max_entries_per_session:
            return StrategyResult(
                reason=(
                    f"Already placed {self._entries_this_window} Chess entr"
                    f"{'y' if self._entries_this_window == 1 else 'ies'} this window "
                    f"(max_entries_per_session={self.settings.max_entries_per_session})"
                ),
                order=None,
            )

        king = market.peer_books.get(self.settings.king_market_key)
        if king is None:
            return StrategyResult(
                reason=f"No data yet for king market {self.settings.king_market_key!r}",
                order=None,
            )

        king_up = king.up_price
        king_down = king.down_price
        x = self.settings.x

        if king_up is not None and king_up >= x and (king_down is None or king_up >= king_down):
            hot_side = Outcome.UP
            king_price = king_up
        elif king_down is not None and king_down >= x:
            hot_side = Outcome.DOWN
            king_price = king_down
        else:
            return StrategyResult(
                reason=(
                    f"King {self.settings.king_market_key} hasn't crossed x={x} "
                    f"(up={king_up}, down={king_down})"
                ),
                order=None,
            )

        if hot_side == Outcome.UP:
            pawn_price = market.up_best_ask
            token_id = market.up_token_id
        else:
            pawn_price = market.down_best_ask
            token_id = market.down_token_id

        if pawn_price is None:
            return StrategyResult(
                reason=f"Pawn has no {hot_side.value.upper()} ask right now",
                order=None,
            )

        threshold = x - self.settings.diff
        if pawn_price > threshold:
            return StrategyResult(
                reason=(
                    f"Pawn {hot_side.value.upper()} price {pawn_price} hasn't lagged enough "
                    f"(needs <= {threshold}, king={king_price})"
                ),
                order=None,
            )

        stop_loss_price: Decimal | None = None
        if self.settings.stop_loss_offset is not None:
            stop_loss_price = pawn_price - self.settings.stop_loss_offset
            if stop_loss_price <= 0:
                return StrategyResult(
                    reason=(
                        f"stop_loss_offset {self.settings.stop_loss_offset} would put "
                        f"the stop at or below 0 from entry {pawn_price}"
                    ),
                    order=None,
                )

        take_profit_price: Decimal | None = None
        if self.settings.take_profit_offset is not None:
            take_profit_price = pawn_price + self.settings.take_profit_offset

        bracket: BracketSpec | None = None
        if take_profit_price is not None or stop_loss_price is not None:
            bracket = BracketSpec(
                take_profit=(
                    OrderIntent(
                        outcome=hot_side,
                        side=OrderSide.SELL,
                        token_id=token_id,
                        amount_usd=self.settings.amount_usd,
                        limit_price=take_profit_price,
                        time_in_force=TimeInForce.GTC,
                    )
                    if take_profit_price is not None
                    else None
                ),
                stop_loss=(
                    OrderIntent(
                        outcome=hot_side,
                        side=OrderSide.SELL,
                        token_id=token_id,
                        amount_usd=self.settings.amount_usd,
                        limit_price=stop_loss_price,
                        time_in_force=TimeInForce.GTC,
                    )
                    if stop_loss_price is not None
                    else None
                ),
            )

        self._entries_this_window += 1

        return StrategyResult(
            reason=(
                f"King {self.settings.king_market_key} {hot_side.value.upper()} reached "
                f"{king_price} >= x={x}; pawn {hot_side.value.upper()} {pawn_price} "
                f"<= {threshold}"
            ),
            order=OrderIntent(
                outcome=hot_side,
                side=OrderSide.BUY,
                token_id=token_id,
                amount_usd=self.settings.amount_usd,
                limit_price=pawn_price,
                time_in_force=TimeInForce.GTC,
                bracket=bracket,
            ),
        )
