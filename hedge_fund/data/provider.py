"""Which raw DataClient a run uses, chosen by DATA_PROVIDER.

"free" (the default) needs no paid key: Yahoo prices, SEC EDGAR filings,
and FMP's free tier for sector and earnings surprises. "fd" is the
Financial Datasets API.
"""

from __future__ import annotations

import os

from hedge_fund.data.client import FDClient
from hedge_fund.data.free import FreeDataClient

PROVIDERS = {"free": FreeDataClient, "fd": FDClient}

# What a run cannot start without, per provider: (label, env var).
REQUIRED_ENV = {
    "free": (("SEC EDGAR contact string", "SEC_USER_AGENT"),),
    "fd": (("Financial Datasets", "FINANCIAL_DATASETS_API_KEY"),),
}


def provider_name() -> str:
    name = os.environ.get("DATA_PROVIDER", "free").strip().lower()
    if name not in PROVIDERS:
        raise ValueError(f"Unknown DATA_PROVIDER {name!r}. Choose one of: {', '.join(PROVIDERS)}.")
    return name


def open_data_client() -> FreeDataClient | FDClient:
    """A fresh raw client for the configured provider. Use it as a context manager."""
    return PROVIDERS[provider_name()]()


def missing_data_env() -> tuple[str, str] | None:
    """(label, env var) of the first setting the data provider still needs."""
    return next(((label, var) for label, var in REQUIRED_ENV[provider_name()] if not os.environ.get(var)), None)
