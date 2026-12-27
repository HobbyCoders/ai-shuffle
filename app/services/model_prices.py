"""Current model prices, read from models.dev and kept in the data folder.

The price tables in ``fluid.providers`` ship with the app, so a model released
after the build has no price until the next update. This service reads the
vendors' own list prices from https://models.dev (a public, open-source model
database, no key and nothing sent about this install), saves them and hands
them to fluid, which prefers them over its tables. A failed or unreadable
answer changes nothing: the last good prices, and the built-in tables under
them, stay in use.
"""

import asyncio
import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from app.db.async_database import run_sync
from fluid.providers.pricing import LIVE_VENDORS, set_live_prices

logger = logging.getLogger(__name__)

URL = "https://models.dev/api.json"
FILE_NAME = "model-prices.json"
FILE_VERSION = 1
START_SECONDS = 60.0  # well after boot
REFRESH_SECONDS = 6 * 3600.0  # an unchanged list answers 304 with no body
RETRY_SECONDS = 3600.0
FETCH_TIMEOUT = 120.0
# USD per million tokens. The dearest model on record lists at $600.
MAX_RATE = 5000.0
# An answer without these is a broken answer, not a price change.
REQUIRED = ("openai", "anthropic")

_FIELDS = (("input", "input"), ("output", "output"), ("cache_read", "cached_input"), ("cache_write", "cache_write"))


def _usable(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 < value <= MAX_RATE


def _rates(cost: Any) -> Optional[dict]:
    """One tier's rates, or None unless both input and output have a price.

    Zero counts as missing. A wrong $0 would hide spending from the owner's
    limit, while a missing price shows as "Unpriced"; an absent cache rate
    bills at the input rate.
    """
    if not isinstance(cost, dict):
        return None
    rates = {}
    for source, field in _FIELDS:
        value = cost.get(source)
        if _usable(value):
            rates[field] = float(value)
    return rates if "input" in rates and "output" in rates else None


def _model(cost: Any) -> Optional[dict]:
    rates = _rates(cost)
    if rates is None:
        return None
    tiers = [t for t in cost.get("tiers") or [] if isinstance(t, dict) and (t.get("tier") or {}).get("type") == "context"]
    if len(tiers) == 1:
        size, long = tiers[0]["tier"].get("size"), _rates(tiers[0])
        if long and isinstance(size, int) and size > 0:
            rates.update(long_over=size, long=long)
    return rates


def parse(feed: Any) -> dict[str, dict[str, dict]]:
    """``{vendor: {model id: rates}}`` for the vendors fluid prices.

    Raises ValueError for an answer that is not the price list; one unusable
    model is skipped.
    """
    if not isinstance(feed, dict):
        raise ValueError("not an object")
    prices = {}
    for vendor in LIVE_VENDORS:
        models = (feed.get(vendor) or {}).get("models")
        found = {}
        for model_id, entry in (models.items() if isinstance(models, dict) else ()):
            try:
                rates = _model(entry.get("cost"))
            except (AttributeError, TypeError):
                continue
            if rates:
                found[model_id] = rates
        if found:
            prices[vendor] = found
    missing = [vendor for vendor in REQUIRED if vendor not in prices]
    if missing:
        raise ValueError(f"no prices for {', '.join(missing)}")
    return prices


def _check(prices: Any) -> None:
    """Raise unless saved ``prices`` are what ``parse`` returns: a damaged file
    must not price a model at $0, nor be kept by the next "unchanged" answer."""
    if any(vendor not in prices for vendor in REQUIRED) or any(vendor not in LIVE_VENDORS for vendor in prices):
        raise ValueError("vendors")
    names = {field for _, field in _FIELDS}
    for models in prices.values():
        if not models:
            raise ValueError("empty vendor")
        for row in models.values():
            tiers = [{k: v for k, v in row.items() if k not in ("long", "long_over")}]
            if "long" in row or "long_over" in row:
                tiers.append(row["long"])
                if type(row["long_over"]) is not int or row["long_over"] <= 0:
                    raise ValueError("long_over")
            for rates in tiers:
                if not {"input", "output"} <= set(rates) <= names or not all(map(_usable, rates.values())):
                    raise ValueError("rates")


def _etag(value: Any) -> Optional[str]:
    """``value`` when it can be sent back as a request header."""
    return value if isinstance(value, str) and value.isascii() and value.isprintable() else None


class ModelPrices:
    def __init__(self) -> None:
        self._path: Optional[Path] = None
        self._etag: Optional[str] = None
        self._task: Optional[asyncio.Task] = None

    def load(self, path: Path) -> None:
        """Use ``path`` as the price file and apply what it holds. Call off the
        event loop, before the first turn can run."""
        self._path, self._etag = path, None
        try:
            data = json.loads(path.read_bytes())
            if data["version"] != FILE_VERSION:
                raise ValueError(f"version {data['version']}")
            _check(data["prices"])
            etag = _etag(data["etag"])
            if etag != data["etag"]:
                raise ValueError("etag")
            set_live_prices(data["prices"], source=f"models.dev, {data['read_on']}")
            self._etag = etag
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001 - damage means fetching again, never a failed boot
            logger.warning("Saved model prices not used, they will be read again: %s", type(e).__name__)

    def start(self) -> None:
        """Keep the prices current, after ``load``. A branch preview only uses its file."""
        if os.environ.get("AI_SHUFFLE_PREVIEW") != "1":
            self._task = asyncio.ensure_future(self._run())

    def stop(self) -> None:
        """Cancel the refresh without waiting for it: nothing depends on its
        end, and the task may belong to another event loop."""
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _run(self) -> None:
        await asyncio.sleep(START_SECONDS)
        while True:
            await asyncio.sleep(REFRESH_SECONDS if await self.refresh() else RETRY_SECONDS)

    async def refresh(self) -> bool:
        """Read the list if it changed. False when it could not be read or used."""
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                response = await asyncio.wait_for(
                    client.get(URL, headers={"If-None-Match": self._etag} if self._etag else {}), FETCH_TIMEOUT)
            if response.status_code == 304:
                return True
            response.raise_for_status()
        except Exception as e:  # noqa: BLE001 - no failed request may end the refresh loop
            logger.info("Model prices not refreshed, keeping the ones in use: %s", type(e).__name__)
            return False
        try:
            count = await run_sync(self._take, response.content, response.headers.get("etag"))
        except Exception as e:  # noqa: BLE001 - whatever the answer holds, the prices in use stay
            logger.warning("Model price list not usable, keeping the prices in use: %s: %s", type(e).__name__, str(e)[:200])
            return False
        logger.info("Model prices updated: %d models", count)
        return True

    def _take(self, body: bytes, etag: Optional[str]) -> int:
        prices, etag = parse(json.loads(body)), _etag(etag)
        read_on = time.strftime("%Y-%m-%d", time.gmtime())
        set_live_prices(prices, source=f"models.dev, {read_on}")
        self._etag = etag
        try:
            self._save({"version": FILE_VERSION, "read_on": read_on, "etag": etag, "prices": prices})
        except OSError as e:
            logger.error("Could not save the model prices: %s", e)
        return sum(map(len, prices.values()))

    def _save(self, data: dict) -> None:
        if self._path is None:
            return
        handle, temporary = tempfile.mkstemp(dir=self._path.parent, prefix=f".{FILE_NAME}.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump(data, out)
            os.replace(temporary, self._path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise


model_prices = ModelPrices()
