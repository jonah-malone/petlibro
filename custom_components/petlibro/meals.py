"""Granary 2 Vision eating records, independent of feeder controls and video."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, time, timedelta, tzinfo
import logging
from math import isfinite

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import IntegrationSetting as Setting
from .meal_archive import Meal, MealArchive

_LOGGER = logging.getLogger(__name__)
_PAGE_SIZE = 100
_DAY = timedelta(days=1)


def _midnight(day: date, tz: tzinfo) -> int:
    return int(datetime.combine(day, time.min, tz).timestamp()) * 1000


def _parse_record(serial: str, record: dict) -> list[Meal]:
    """A single bowl event can contain several independently identified visits."""
    timestamp = record.get("recordTime")
    if record.get("type") != "MEAL_RECORD" or type(timestamp) is not int:
        raise UpdateFailed("Invalid meal time or type")
    parts = record.get("petsInfo")
    if not isinstance(parts, list) or not parts:
        raise UpdateFailed("Missing meal breakdown")
    meals = []
    for part in parts:
        if not isinstance(part, dict):
            raise UpdateFailed("Invalid meal breakdown")
        record_id = part.get("petEatingRecordId")
        pet_id = part.get("petId")
        grams = part.get("intake")
        duration = part.get("duration")
        if (not record_id or type(grams) not in (int, float) or not isfinite(grams)
                or grams < 0 or type(duration) is not int or duration < 0):
            raise UpdateFailed("Invalid per-pet meal record")
        # The API uses -1 when recognition cannot match a pet.
        pet = None if pet_id in (None, 0, -1, "", "0", "-1") else str(pet_id)
        meals.append(Meal(serial, str(record_id), pet, timestamp, grams, duration))
    return meals


async def fetch_meals(session, serial: str, start: int, end: int) -> list[Meal]:
    """Read an inclusive millisecond window. A full page may be truncated."""
    days = await session.post(
        "/device/workRecord/list", expect_list=True,
        json={"deviceSn": serial, "startTime": start, "endTime": end,
              "size": _PAGE_SIZE, "type": ["MEAL_RECORD"]},
    )
    records = []
    for day in days:
        if not isinstance(day, dict) or not isinstance(day.get("workRecords"), list):
            raise UpdateFailed("Missing meal records")
        records.extend(day["workRecords"])
    if any(not isinstance(r, dict) or type(r.get("recordTime")) is not int
           or not start <= r["recordTime"] <= end for r in records):
        raise UpdateFailed("Meal record outside requested interval")
    if len(records) >= _PAGE_SIZE:
        if start == end:
            raise UpdateFailed("Cannot retrieve a complete page of meals")
        middle = (start + end) // 2
        earlier = await fetch_meals(session, serial, start, middle)
        earlier.extend(await fetch_meals(session, serial, middle + 1, end))
        return earlier
    return [meal for record in records for meal in _parse_record(serial, record)]


class MealCoordinator(DataUpdateCoordinator):
    """Poll current totals separately, backfilling completed local days newest first."""

    def __init__(self, hub):
        self.hub = hub
        self.entry = hub.entry
        self.tz = dt_util.get_default_time_zone()
        super().__init__(hub.hass, _LOGGER, name="PETLIBRO meals", config_entry=hub.entry,
                         update_interval=timedelta(minutes=self.option(Setting.MEAL_POLL_MINUTES)))
        self.archive = MealArchive(hub.hass, hub.entry.entry_id, self.tz)
        self._index = Store(hub.hass, 1, f"petlibro.coverage.{hub.entry.entry_id}", private=True, atomic_writes=True)
        self._lock = asyncio.Lock()
        self._covered: set[str] | None = None
        self._backfill = None
        self._daily: dict[date, dict[str | None, float]] = {}
        self.today: date | None = None
        self.previous: dict[str | None, Meal] = {}

    def option(self, key: Setting):
        return self.entry.options.get(key, key.default)

    async def _fetch(self, day: date, end: int) -> list[Meal]:
        start = _midnight(day, self.tz)
        result = []
        for serial in sorted(self.hub.meal_feeders):
            result.extend(await fetch_meals(self.hub.api.session, serial, start, end))
        return result

    def _index_data(self) -> dict:
        return {"days": sorted(self._covered), "feeders": sorted(self.hub.meal_feeders),
                "unidentified": self.option(Setting.MEAL_KEEP_UNIDENTIFIED)}

    def _summarize(self, day: date, meals: list[Meal]) -> None:
        totals = defaultdict(float)
        for meal in meals:
            totals[meal.pet_id] += meal.grams
        self._daily[day] = dict(totals)

    def daily_grams(self, pet_id: str) -> dict[str, float]:
        """Completed local dates only. Don't invent zeroes before enrollment."""
        pet = self.hub.pets[pet_id]
        return {
            day.isoformat(): totals.get(pet_id, 0)
            for day, totals in self._daily.items()
            if pet_id in totals or (
                pet.created_ms is not None and pet.created_ms <= _midnight(day, self.tz)
            )
        }

    def average(self, pet_id: str, days: int) -> float | None:
        """Never count gaps or today's partial intake as a complete day."""
        pet = self.hub.pets.get(pet_id)
        if pet is None or pet.created_ms is None:
            return None
        if pet.created_ms > _midnight(self.today - days * _DAY, self.tz):
            return None
        total = 0.0
        for offset in range(1, days + 1):
            values = self._daily.get(self.today - offset * _DAY)
            if values is None:
                return None
            total += values.get(pet_id, 0)
        return round(total / days, 1)

    async def _prepare(self, today: date) -> None:
        retention = self.option(Setting.MEAL_RETENTION_DAYS)
        keep = self.option(Setting.MEAL_KEEP_UNIDENTIFIED)
        await self.archive.prune(today, retention, keep)
        self.previous = await self.archive.latest_before(today)
        if self._covered is None:
            data = await self._index.async_load() or {}
            self._covered = set(data.get("days", []))
            if (data.get("feeders") != sorted(self.hub.meal_feeders)
                    or (keep and not data.get("unidentified"))):
                self._covered.clear()
        if retention:
            cutoff = (today - (retention - 1) * _DAY).isoformat()
            self._covered = {d for d in self._covered if d >= cutoff}
        self._daily.clear()
        for offset in range(1, 31):
            day = today - offset * _DAY
            if day.isoformat() in self._covered:
                self._summarize(day, await self.archive.read(day))
        await self._index.async_save(self._index_data())

    async def _async_update_data(self) -> dict[str | None, list[Meal]]:
        now = dt_util.now(self.tz)
        today = now.date()
        try:
            async with self._lock:
                if self.today != today:
                    await self._prepare(today)
                meals = await self._fetch(today, int(now.timestamp() * 1000))
                records = await self.archive.merge(today, meals)
                self.today = today
        except HomeAssistantError as err:
            raise UpdateFailed(f"Meal archive update failed: {err}") from err
        if not self._backfill or self._backfill.done():
            self._backfill = self.entry.async_create_background_task(
                self.hass, self._fill_history(today), "PETLIBRO meal history"
            )
        grouped = defaultdict(list)
        for record in records:
            grouped[record.pet_id].append(record)
        return dict(grouped)

    async def _fill_history(self, today: date) -> None:
        days = self.option(Setting.MEAL_BACKFILL_DAYS)
        retention = self.option(Setting.MEAL_RETENTION_DAYS)
        if retention:
            days = min(days, retention - 1)
        try:
            for offset in range(1, days + 1):
                day = today - offset * _DAY
                if day.isoformat() in self._covered:
                    continue
                # Pace historical calls and let live polls and local reads run first.
                await asyncio.sleep(2)
                async with self._lock:
                    if today != self.today:
                        return
                    records = await self._fetch(day, _midnight(day + _DAY, self.tz) - 1)
                    meals = await self.archive.merge(day, records)
                    self._covered.add(day.isoformat())
                    for meal in meals:
                        prior = self.previous.get(meal.pet_id)
                        if prior is None or meal.timestamp > prior.timestamp:
                            self.previous[meal.pet_id] = meal
                    if offset <= 30:
                        self._summarize(day, meals)
                    await self._index.async_save(self._index_data())
                self.async_update_listeners()
        except (ClientError, TimeoutError, HomeAssistantError, UpdateFailed) as err:
            _LOGGER.warning("Meal backfill stopped at %s; retrying next poll: %s", day, err)

    async def history(self, day: date) -> dict:
        """Serve archived data even when the cloud is unavailable."""
        async with self._lock:
            meals = await self.archive.read(day)
            complete = day.isoformat() in (self._covered or ())
        return {
            "date": day.isoformat(), "complete": complete,
            "meals": [
                {"pet_id": m.pet_id, "record_id": m.record_id,
                 "pet_name": self.hub.pets[m.pet_id].name if m.pet_id in self.hub.pets else None,
                 "start": datetime.fromtimestamp(m.timestamp / 1000, self.tz).isoformat(),
                 "grams": m.grams, "duration_seconds": m.duration}
                for m in meals
            ],
        }
