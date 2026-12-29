from __future__ import annotations

from typing import Any

import pandas as pd


FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def formula_safe_value(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def formula_safe_frame(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.map(formula_safe_value)
