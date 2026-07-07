from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MarketConfig:
    key: str
    symbol: str
    rtds_symbol: str
    window_seconds: int
    slug_template: str
    price_variant: str
    max_lookup_attempts: int = 10
    lookup_retry_seconds: float = 0.35

    def slug_for_start(self, start_ts: int) -> str:
        return self.slug_template.format(start_ts=start_ts)


MARKET_CONFIGS: dict[str, MarketConfig] = {
    "btc-15m": MarketConfig(
        key="btc-15m",
        symbol="BTC",
        rtds_symbol="btc/usd",
        window_seconds=15 * 60,
        slug_template="btc-updown-15m-{start_ts}",
        price_variant="fifteen",
    ),
    "eth-15m": MarketConfig(
        key="eth-15m",
        symbol="ETH",
        rtds_symbol="eth/usd",
        window_seconds=15 * 60,
        slug_template="eth-updown-15m-{start_ts}",
        price_variant="fifteen",
    ),
    "btc-5m": MarketConfig(
        key="btc-5m",
        symbol="BTC",
        rtds_symbol="btc/usd",
        window_seconds=5 * 60,
        slug_template="btc-updown-5m-{start_ts}",
        price_variant="five",
    ),
}

DEFAULT_MARKET_KEY = "btc-15m"

def get_market_config(market: str | MarketConfig = DEFAULT_MARKET_KEY) -> MarketConfig:
    if isinstance(market, MarketConfig):
        return market

    try:
        return MARKET_CONFIGS[market]
    except KeyError as exc:
        available = ", ".join(sorted(MARKET_CONFIGS))
        raise ValueError(f"Unknown market {market!r}. Available markets: {available}") from exc
