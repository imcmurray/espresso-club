from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict


class Drink(BaseModel):
    id: str
    name: str
    emoji: str
    price_usd: float
    description: str = ""


class DrinksConfig(BaseModel):
    drinks: list[Drink]
    topup_amounts_usd: list[float]
    low_balance_threshold_usd: float

    def get(self, drink_id: str) -> Drink | None:
        for d in self.drinks:
            if d.id == drink_id:
                return d
        return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    lnbits_url: str = "http://lnbits:5000"
    lnbits_admin_key: str = ""

    phoenixd_url: str = "http://phoenixd:9740"

    lnbits_credentials_file: str = "/lnbits-data/admin.json"
    phoenixd_conf_file: str = "/phoenixd-data/phoenix.conf"

    relay_driver: str = "simulator"
    shelly_host: str = ""
    grinder_pulse_seconds: int = 30

    drinks_config: str = "/app/drinks.yaml"
    database_path: str = "/data/espresso.sqlite3"

    btc_usd_rate: float = 50000.0

    topup_min_usd: float = 1.0
    topup_max_usd: float = 200.0


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_drinks() -> DrinksConfig:
    settings = get_settings()
    raw = yaml.safe_load(Path(settings.drinks_config).read_text())
    return DrinksConfig(**raw)


def usd_to_sats(usd: float, btc_usd: float | None = None) -> int:
    """Convert USD to integer satoshis at the configured rate.

    For a real production deployment this should hit a live price feed; for an
    espresso club where prices are cents, a configured rate is fine and gives
    you predictability. Tune via BTC_USD_RATE env var.
    """
    rate = btc_usd if btc_usd is not None else get_settings().btc_usd_rate
    sats_per_usd = 100_000_000 / rate
    return int(round(usd * sats_per_usd))


def price_to_sats(price_usd: float) -> int:
    """Sats to charge for a drink. Raises ValueError if it cannot be sold."""
    if not math.isfinite(price_usd) or price_usd < 0:
        raise ValueError("price must be a positive number")
    try:
        sats = usd_to_sats(price_usd)
    except OverflowError:
        raise ValueError("price is too large") from None
    if sats < 1:
        raise ValueError("price must be worth at least 1 sat")
    if sats > 2**63 - 1:   # SQLite's largest integer
        raise ValueError("price is too large")
    return sats


def topup_amount_ok(amount_usd: float) -> bool:
    settings = get_settings()
    return (math.isfinite(amount_usd)
            and settings.topup_min_usd <= amount_usd <= settings.topup_max_usd)


def sats_to_usd(sats: int, btc_usd: float | None = None) -> float:
    rate = btc_usd if btc_usd is not None else get_settings().btc_usd_rate
    return (sats / 100_000_000) * rate
