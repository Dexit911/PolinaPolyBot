from dataclasses import dataclass
from decimal import Decimal
from strategies.polina import PolinaSettings

DEFAULT_POLINA_SETTINGS = PolinaSettings(
    threshold_up=Decimal("50"),
    threshold_down=Decimal("50"),
    min_stake_value=Decimal("0.68"),
    max_stake_value=Decimal("0.72"),
    trade_amount_usd=Decimal("5"),
)