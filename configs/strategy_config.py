"""Which strategy runs by default.

Same shape as configs/market_config.py's DEFAULT_MARKET_KEY -- plain
data, no imports from strategies/ (the actual strategy-building wiring
lives in strategies/registry.py, which does need to import the strategy
classes and their settings). Kept separate so this file stays a single,
trivially UI-editable string, ready for a future Run-tab dropdown the
same shape as the existing Market combobox.
"""

DEFAULT_STRATEGY_KEY = "polina"
