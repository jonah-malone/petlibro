"""Private, per-entry meal history. The coordinator serializes archive calls."""

from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store


@dataclass(frozen=True, slots=True)
class Meal:
    """A normalized feeder record, with time in Unix milliseconds."""

    feeder: str
    record_id: str
    pet_id: str | None
    timestamp: int
    grams: float
    duration: int


_Key = tuple[str, str]


class MealArchive:
    """Index local days once per startup, rewriting only changed monthly stores."""

    def __init__(self, hass: HomeAssistant, entry_id: str, tz: tzinfo) -> None:
        self._hass = hass
        self._prefix = f"petlibro.meals.{entry_id}."
        self._tz = tz
        self._months: dict[str, dict[_Key, Meal]] = {}
        self._locations: dict[_Key, str] = {}
        self._days: dict[date, dict[_Key, Meal]] = {}
        self._loaded = False
        self._cutoff = 0
        self._keep_unidentified = True

    def _store(self, month: str) -> Store:
        return Store(
            self._hass, 1, self._prefix + month, private=True,
            atomic_writes=True, serialize_in_event_loop=False,
        )

    def _find_months(self, directory: Path) -> list[str]:
        # Discover chunks without a second, independently committed manifest.
        try:
            return [
                suffix
                for path in directory.iterdir()
                if path.name.startswith(self._prefix)
                and len(suffix := path.name.removeprefix(self._prefix)) == 6
                and suffix.isdecimal()
            ]
        except FileNotFoundError:
            return []

    def _day(self, meal: Meal) -> date:
        return datetime.fromtimestamp(meal.timestamp // 1000, self._tz).date()

    def _replace(self, month: str, records: dict[_Key, Meal]) -> None:
        for key, meal in self._months.pop(month, {}).items():
            del self._locations[key]
            day = self._day(meal)
            del self._days[day][key]
            if not self._days[day]:
                del self._days[day]
        if records:
            self._months[month] = records
            for key, meal in records.items():
                self._locations[key] = month
                self._days.setdefault(self._day(meal), {})[key] = meal

    async def _load(self) -> None:
        if self._loaded:
            return
        directory = Path(self._store("").path).parent
        months = await self._hass.async_add_executor_job(self._find_months, directory)
        for month in months:
            rows = await self._store(month).async_load()
            records = {}
            for row in rows or ():
                meal = Meal(**row)
                records[meal.feeder, meal.record_id] = meal
            self._replace(month, records)
        self._loaded = True

    async def _save(self, month: str, records: dict[_Key, Meal]) -> None:
        store = self._store(month)
        if records:
            rows = [
                {
                    "feeder": m.feeder, "record_id": m.record_id, "pet_id": m.pet_id,
                    "timestamp": m.timestamp, "grams": m.grams, "duration": m.duration,
                }
                for m in records.values()
            ]
            await store.async_save(rows)
            # Store logs some write failures without raising. Never advance the
            # in-memory indexes past the durable data, even on a full disk.
            if await store.async_load() != rows:
                raise HomeAssistantError(f"Failed to persist meal archive for {month}")
        else:
            await store.async_remove()
        self._replace(month, records)

    async def read(self, day: date) -> list[Meal]:
        """Return a chronological snapshot of a local calendar day."""
        await self._load()
        return sorted(self._days.get(day, {}).values(), key=lambda meal: meal.timestamp)

    async def latest_before(self, day: date) -> dict[str | None, Meal]:
        """Find the last retained visit per pet for a new day's initial snapshot."""
        await self._load()
        latest = {}
        for recorded_day, meals in self._days.items():
            if recorded_day < day:
                for meal in meals.values():
                    prior = latest.get(meal.pet_id)
                    if prior is None or prior.timestamp < meal.timestamp:
                        latest[meal.pet_id] = meal
        return latest

    async def merge(self, day: date, meals: list[Meal]) -> list[Meal]:
        """Upsert a possibly partial day, preserving records absent from the poll."""
        await self._load()
        month = day.strftime("%Y%m")
        changes: dict[str, dict[_Key, Meal]] = {}
        for meal in meals:
            if self._day(meal) != day or day.toordinal() < self._cutoff:
                continue
            key = (meal.feeder, meal.record_id)
            # Keep an identity in its original chunk even if a correction moves
            # its local date. A correction then needs only one atomic write.
            bucket = self._locations.get(key, month)
            current = self._months.get(bucket, {})
            records = changes.get(bucket, current)
            replacement = meal if self._keep_unidentified or meal.pet_id is not None else None
            if records.get(key) == replacement:
                continue
            if records is current:
                changes[bucket] = records = current.copy()
            if replacement is None:
                del records[key]
            else:
                records[key] = replacement
        for bucket, records in changes.items():
            if records != self._months.get(bucket, {}):
                await self._save(bucket, records)
        return await self.read(day)

    async def prune(self, today: date, retention_days: int, keep_unidentified: bool) -> None:
        """Apply a rolling inclusive calendar window and remember it for backfill."""
        await self._load()
        cutoff = today.toordinal() - retention_days + 1 if retention_days else 0
        if cutoff == self._cutoff and keep_unidentified == self._keep_unidentified:
            return
        changes: dict[str, dict[_Key, Meal]] = {}
        for day, meals in self._days.items():
            expired = day.toordinal() < cutoff
            if not expired and (keep_unidentified or not self._keep_unidentified):
                continue
            for key, meal in meals.items():
                if expired or meal.pet_id is None:
                    month = self._locations[key]
                    if month not in changes:
                        changes[month] = self._months[month].copy()
                    del changes[month][key]
        for month, records in changes.items():
            await self._save(month, records)
        self._cutoff = cutoff
        self._keep_unidentified = keep_unidentified
