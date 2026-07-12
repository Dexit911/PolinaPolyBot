from dataclasses import dataclass

from configs.timeframe_config import get_timeframe_config


@dataclass(frozen=True, slots=True)
class MarketConfig:
    key: str
    symbol: str
    rtds_symbol: str
    timeframe_key: str
    slug_template: str
    price_variant: str
    max_lookup_attempts: int = 10
    lookup_retry_seconds: float = 0.35

    @property
    def window_seconds(self) -> int:
        return get_timeframe_config(self.timeframe_key).window_seconds

    def slug_for_start(self, start_ts: int) -> str:
        return self.slug_template.format(start_ts=start_ts)

    def start_ts_for_slug(self, slug: str) -> int | None:
        """Reverse of slug_for_start() -- the start_ts a slug was built
        from, or None if it doesn't match this market's template at all
        (e.g. it belongs to a different configured market). Used by
        trading/pending_resolution.py to check whether a pending ledger
        record belongs to the currently active market before notifying
        the running strategy about it.
        """
        prefix = self.slug_template.split("{", 1)[0]
        if not slug.startswith(prefix):
            return None
        try:
            return int(slug[len(prefix):])
        except ValueError:
            return None


MARKET_CONFIGS: dict[str, MarketConfig] = {
    "btc-15m": MarketConfig(
        key="btc-15m",
        symbol="BTC",
        rtds_symbol="btc/usd",
        timeframe_key="15m",
        slug_template="btc-updown-15m-{start_ts}",
        price_variant="fifteen",
    ),
    "eth-15m": MarketConfig(
        key="eth-15m",
        symbol="ETH",
        rtds_symbol="eth/usd",
        timeframe_key="15m",
        slug_template="eth-updown-15m-{start_ts}",
        price_variant="fifteen",
    ),
    "btc-5m": MarketConfig(
        key="btc-5m",
        symbol="BTC",
        rtds_symbol="btc/usd",
        timeframe_key="5m",
        slug_template="btc-updown-5m-{start_ts}",
        price_variant="five",
    ),
}

DEFAULT_MARKET_KEY = "btc-5m"

def get_market_config(market: str | MarketConfig = DEFAULT_MARKET_KEY) -> MarketConfig:
    if isinstance(market, MarketConfig):
        return market

    try:
        return MARKET_CONFIGS[market]
    except KeyError as exc:
        available = ", ".join(sorted(MARKET_CONFIGS))
        raise ValueError(f"Unknown market {market!r}. Available markets: {available}") from exc
