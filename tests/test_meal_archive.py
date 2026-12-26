"""Exercise the archive with real Home Assistant storage in a temporary config."""

from dataclasses import replace
from datetime import UTC, date, datetime
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from custom_components.petlibro.meal_archive import Meal, MealArchive


TZ = ZoneInfo("America/New_York")


def meal(record_id: str, instant: str) -> Meal:
    timestamp = int(datetime.fromisoformat(instant).timestamp() * 1000)
    return Meal("feeder-a", record_id, "pet-a", timestamp, 8.5, 60)


class TestMealArchive(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.archive = MealArchive(self.hass, "entry", TZ)

    async def test_partial_polls_corrections_and_restart(self):
        day = date(2025, 1, 31)
        first = meal("1", "2025-02-01T03:00:00Z")
        second = replace(meal("1", "2025-02-01T04:59:59.999Z"), feeder="feeder-b")
        corrected = replace(first, grams=11, duration=80, pet_id="pet-b")
        await self.archive.merge(day, [second, first, first])
        await self.archive.merge(day, [corrected])
        restarted = MealArchive(self.hass, "entry", TZ)
        self.assertEqual(await restarted.read(day), [corrected, second])
        self.assertEqual(await MealArchive(self.hass, "other", TZ).read(day), [])
        with patch.object(Store, "async_save") as save, patch.object(Store, "async_load") as load:
            self.assertEqual(await restarted.merge(day, [corrected]), [corrected, second])
            await restarted.prune(day, 365, True)
            await restarted.prune(day, 365, True)
            save.assert_not_awaited()
            load.assert_not_awaited()

        feb = date(2025, 2, 1)
        moved = meal("1", "2025-02-01T05:00:00Z")
        self.assertEqual(await restarted.merge(feb, [moved]), [moved])
        restored = MealArchive(self.hass, "entry", TZ)
        self.assertEqual(await restored.read(day), [second])
        self.assertEqual(await restored.read(feb), [moved])
        utc = MealArchive(self.hass, "entry", UTC)
        self.assertEqual(await utc.read(feb), [second, moved])

    async def test_calendar_retention_dst_and_unidentified(self):
        old = date(2025, 10, 31)
        previous = date(2025, 11, 1)
        today = date(2025, 11, 2)
        early = meal("3", "2025-11-02T05:30:00Z")
        late = replace(meal("4", "2025-11-02T06:30:00Z"), pet_id=None)
        yesterday = meal("2", "2025-11-02T03:59:59Z")
        await self.archive.merge(old, [meal("1", "2025-10-31T12:00:00Z")])
        await self.archive.merge(previous, [yesterday])
        await self.archive.merge(today, [late, early, yesterday])
        await self.archive.prune(today, 0, True)
        self.assertTrue(await self.archive.read(old))
        self.assertEqual(await self.archive.read(today), [early, late])
        await self.archive.prune(today, 2, True)
        self.assertEqual(await self.archive.read(old), [])
        self.assertEqual(await self.archive.read(previous), [yesterday])
        await self.archive.prune(today, 1, False)
        self.assertEqual(await self.archive.merge(previous, [yesterday]), [])
        self.assertEqual(await self.archive.merge(today, [late]), [early])
        restored = MealArchive(self.hass, "entry", TZ)
        self.assertEqual(await restored.read(old), [])
        self.assertEqual(await restored.read(previous), [])
        self.assertEqual(await restored.read(today), [early])

    async def test_failed_save_does_not_hide_retry(self):
        day = date(2025, 3, 1)
        original = meal("1", "2025-03-01T12:00:00Z")
        corrected = replace(original, grams=12)
        await self.archive.merge(day, [original])
        # HA Store can log a write failure and return normally.
        with patch.object(Store, "async_save", return_value=None):
            with self.assertRaises(HomeAssistantError):
                await self.archive.merge(day, [corrected])
        self.assertEqual(await self.archive.read(day), [original])
        await self.archive.merge(day, [corrected])
        restored = MealArchive(self.hass, "entry", TZ)
        self.assertEqual(await restored.read(day), [corrected])
