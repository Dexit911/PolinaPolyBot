"""Render Python values back into literal source text.

Used by ui/config_writer.py to regenerate configs/*.py files from settings
built out of the UI's forms. Deliberately narrow -- only the value types
that actually appear in PolinaSettings, RiskSettings, and
ScheduleConfig/TimeWindow are supported. Anything else is a bug in the
caller, not something to silently coerce.
"""

import json
from datetime import time
from decimal import Decimal

from strategies.types import BetSizingMode
from trading.schedule import ScheduleMode, Weekday


def render_literal(value: object) -> str:
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    # Weekday is an IntEnum -- it must be checked before the plain-int
    # branch below, or every Weekday value renders as a bare integer.
    if isinstance(value, Weekday):
        return f"Weekday.{value.name}"
    # BetSizingMode is a StrEnum -- it must be checked before the plain-str
    # branch below, or every value renders as a bare quoted string instead
    # of the enum member (still equal by value, but not what a human
    # hand-reading configs/instances.py would expect from every other
    # enum here).
    if isinstance(value, BetSizingMode):
        return f"BetSizingMode.{value.name}"
    # ScheduleMode is a StrEnum too -- same reasoning as BetSizingMode above.
    if isinstance(value, ScheduleMode):
        return f"ScheduleMode.{value.name}"
    if isinstance(value, Decimal):
        return f'Decimal("{format(value, "f")}")'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, time):
        parts = [value.hour, value.minute]
        if value.second:
            parts.append(value.second)
        return f"time({', '.join(str(part) for part in parts)})"
    raise TypeError(f"render_literal: no renderer for {type(value)!r}")
