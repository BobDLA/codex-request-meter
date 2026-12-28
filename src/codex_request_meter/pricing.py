"""Resolve per-million token prices from local configuration and CC Switch."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path


RATE_FIELDS = (
    "input_per_million",
    "output_per_million",
    "cached_input_per_million",
    "cache_write_input_per_million",
)
CC_SWITCH_PREFIX = re.compile(r"ccs-[^/]+/")
FIREWORKS_FLEX = "deepseek-v4p1-flash-1214-flex"
FIREWORKS_FLEX_PATH = f"accounts/fireworks/routers/{FIREWORKS_FLEX}"
GPT_EFFORT = re.compile(r"(gpt-[a-z0-9.-]+)[@-](minimal|low|medium|high|xhigh)")


def bundled_pricing_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "pricing.json"


def _read_prices(path: Path) -> tuple[str, dict[str, dict[str, float]]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "USD", {}
    if not isinstance(raw, dict):
        return "USD", {}
    currency = str(raw.get("currency", "USD"))
    models = raw.get("models")
    if not isinstance(models, dict):
        return currency, {}
    return currency, {
        model: _valid_rates(rates)
        for model, rates in models.items()
        if isinstance(rates, dict)
    }


def _valid_rates(rates: dict) -> dict[str, float]:
    result = {}
    for key in RATE_FIELDS:
        value = rates.get(key)
        if not isinstance(value, (int, float, str)) or isinstance(value, bool):
            continue
        try:
            price = float(value)
        except (ValueError, OverflowError):
            continue
        if math.isfinite(price) and price >= 0:
            result[key] = price
    return result


def _model_ids(model: str) -> tuple[str, ...]:
    ids = [model]
    prefix = CC_SWITCH_PREFIX.match(model)
    if prefix:
        stripped = model[prefix.end():]
        if stripped:
            ids.append(stripped)
    for candidate in list(ids):
        match = GPT_EFFORT.fullmatch(candidate)
        if match:
            base, effort = match.groups()
            separator = "-" if "@" in candidate else "@"
            for alias in (f"{base}{separator}{effort}", base):
                if alias not in ids:
                    ids.append(alias)
        if candidate == FIREWORKS_FLEX_PATH and FIREWORKS_FLEX not in ids:
            ids.append(FIREWORKS_FLEX)
    return tuple(ids)


@dataclass(frozen=True)
class PriceTable:
    currency: str
    models: dict[str, dict[str, float]]
    cc_switch_db: Path | None = None

    @classmethod
    def load(cls, path: Path, *, cc_switch_db: Path | None = None) -> PriceTable:
        currency, models = _read_prices(path)
        if cc_switch_db is None:
            cc_switch_db = Path.home() / ".cc-switch" / "cc-switch.db"
        return cls(currency, models, cc_switch_db)

    @cached_property
    def _cc_switch_models(self) -> dict[str, dict[str, float]]:
        if self.cc_switch_db is None:
            return {}
        try:
            uri = self.cc_switch_db.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as connection:
                rows = connection.execute(
                    """
                    SELECT model_id, input_cost_per_million, output_cost_per_million,
                           cache_read_cost_per_million, cache_creation_cost_per_million
                    FROM model_pricing
                    """
                ).fetchall()
        except sqlite3.Error:
            return {}
        return {
            model: _valid_rates(dict(zip(RATE_FIELDS, rates)))
            for model, *rates in rows
            if isinstance(model, str)
        }

    @cached_property
    def _bundled_models(self) -> dict[str, dict[str, float]]:
        return _read_prices(bundled_pricing_path())[1]

    def rates_for(
        self, model: str, required: tuple[str, ...] = RATE_FIELDS[:2]
    ) -> dict[str, float] | None:
        model_ids = _model_ids(model)
        for model_id in model_ids:
            if model_id in self.models:
                return self.models[model_id]
            for pattern, rates in self.models.items():
                if pattern.endswith("*") and model_id.startswith(pattern[:-1]):
                    return rates
        if self.currency.upper() == "USD":
            for model_id in model_ids:
                rates = self._cc_switch_models.get(model_id)
                if rates is None or not all(key in rates for key in required):
                    continue
                if model_id == FIREWORKS_FLEX and model != model_id:
                    # The short CC Switch row uses zero to indicate no write surcharge.
                    if rates.get("cache_write_input_per_million") == 0:
                        return {**rates, "cache_write_input_per_million": rates["input_per_million"]}
                return rates
            for model_id in model_ids:
                rates = self._bundled_models.get(model_id)
                if rates is not None and all(key in rates for key in required):
                    return rates
        return None

    def estimate(self, model: str, usage: dict[str, int]) -> float | None:
        cached = usage.get("cached_input_tokens", 0)
        cache_write = usage.get("cache_write_input_tokens", 0)
        plain_input = max(0, usage.get("input_tokens", 0) - cached - cache_write)
        counts = (plain_input, usage.get("output_tokens", 0), cached, cache_write)
        required = RATE_FIELDS[:2] + tuple(
            key for count, key in zip(counts[2:], RATE_FIELDS[2:]) if count
        )
        rates = self.rates_for(model, required)
        if rates is None or any(key not in rates for key in required):
            return None
        return sum(count * rates.get(key, 0) for count, key in zip(counts, RATE_FIELDS)) / 1_000_000
