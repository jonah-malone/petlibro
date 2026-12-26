"""Check correct intake for overlapping diners, full pages and cloud interruptions."""
import asyncio
from datetime import UTC, date, datetime
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.petlibro.meals import MealCoordinator, _midnight, fetch_meals
from custom_components.petlibro.meal_sensors import async_setup_meal_sensors
from custom_components.petlibro.services import async_setup_services


def visit(key, pet, amount):
    return {"petEatingRecordId": key, "petId": pet, "intake": amount, "duration": 90}


def group(timestamp, *parts):
    return {"type": "MEAL_RECORD", "recordTime": timestamp, "petsInfo": parts and list(parts)}


class TestMeals(IsolatedAsyncioTestCase):
    async def test_split_capped_page_and_reject_incomplete_data(self):
        items = [group(n, visit(str(n), 1, n)) for n in range(102)]

        async def page(path, *, json, expect_list):
            return [{"workRecords": items[json['startTime']:json['endTime'] + 1][-json['size']:]}]

        meals = await fetch_meals(SimpleNamespace(post=page), "a", 0, 101)
        self.assertEqual([m.grams for m in meals], list(range(102)))
        for bad in (group(5), group(5, visit('id', 1, None)), group(10, visit('id', 1, 1))):
            session = SimpleNamespace(post=AsyncMock(return_value=[{"workRecords": [bad]}]))
            with self.assertRaises(UpdateFailed):
                await fetch_meals(session, "a", 0, 9)

    async def test_backfill_and_restart(self):
        storage = TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        hass = HomeAssistant(storage.name)
        today = date(2026, 3, 9)
        yesterday = date(2026, 3, 8)
        zone = ZoneInfo("America/New_York")
        midnight = _midnight(today, zone)
        prior = _midnight(yesterday, zone)
        self.assertEqual(midnight - prior, 23 * 3600000)
        now = datetime(2026, 3, 9, 12, tzinfo=UTC)
        session = SimpleNamespace(post=AsyncMock(side_effect=[
            [{"workRecords": [group(midnight, visit('a', 1, 6), visit('b', 2, 1)),
                              group(midnight + 1, visit('c', -1, 3))]}],
            [{"workRecords": [group(midnight - 1, visit('older', 1, 10))]}],
            [],
        ]))
        entry = SimpleNamespace(
            entry_id='sample', options={'meal_backfill_days': 1}, pref_disable_polling=False,
            async_on_unload=Mock(), title='sample',
            async_create_background_task=lambda h, coro, name: asyncio.create_task(coro),
        )
        pet = SimpleNamespace(id=1, name='Tabby', created_ms=prior, device_identifiers={('petlibro', 1)})
        hub = SimpleNamespace(hass=hass, entry=entry, api=SimpleNamespace(session=session),
                              meal_feeders={'a'}, pets={'1': pet})
        hass.data['petlibro'] = {'sample': hub}
        await async_setup_services(hass)
        sensors = []
        with (patch('custom_components.petlibro.meals.dt_util.get_default_time_zone', return_value=zone),
              patch('custom_components.petlibro.meals.dt_util.now', return_value=now),
              patch('custom_components.petlibro.meals.asyncio.sleep', new=AsyncMock())):
            await async_setup_meal_sensors(hub, sensors.extend)
            await hub.meals._backfill
            by_key = {(s._pet_id, s.entity_description.key): s for s in sensors}
            self.assertEqual(by_key['1', 'food_today'].native_value, 6)
            self.assertEqual(by_key['1', 'meals_today'].native_value, 1)
            self.assertEqual(by_key[None, 'food_today'].native_value, 3)
            self.assertEqual(by_key['1', 'food_today'].last_reset.timestamp() * 1000, midnight)
            self.assertIsNone(by_key['1', 'mean_7'].native_value)
            self.assertEqual(hub.meals.average('1', 1), 10)
            self.assertEqual(by_key['1', 'food_today'].extra_state_attributes,
                             {'daily_grams': {'2026-03-08': 10}})
            self.assertIsNone(by_key[None, 'food_today'].extra_state_attributes)
            # A late enrollment leaves earlier days blank, not zero. A real
            # first meal on the enrollment date must still be shown.
            registered = SimpleNamespace(created_ms=midnight)
            hub.pets['3'] = registered
            self.assertEqual(hub.meals.daily_grams('3'), {})
            registered.created_ms = prior
            self.assertEqual(hub.meals.daily_grams('3'), {'2026-03-08': 0})
            # Don't treat days before recognition was possible as fasting.
            pet.created_ms = prior + 1
            self.assertIsNone(hub.meals.average('1', 1))
            self.assertEqual(hub.meals.daily_grams('1'), {'2026-03-08': 10})
            pet.created_ms = None
            self.assertIsNone(hub.meals.average('1', 1))
            pet.created_ms = prior
            self.assertEqual(session.post.await_args.kwargs['json']['startTime'], prior)
            self.assertEqual(session.post.await_args.kwargs['json']['endTime'], midnight - 1)
            hub.meals = MealCoordinator(hub)
            await hub.meals.async_refresh()
            await hub.meals._backfill
            self.assertEqual(session.post.await_count, 3)
            self.assertEqual(hub.meals.data['1'][0].grams, 6)
            self.assertEqual(hub.meals.daily_grams('1'), {'2026-03-08': 10})
            self.assertEqual(hub.meals.previous['1'].grams, 10)
            history = await hass.services.async_call('petlibro', 'get_meal_history',
                {'date': yesterday.isoformat(), 'config_entry_id': 'sample'}, blocking=True, return_response=True)
            self.assertTrue(history['complete'])
            self.assertEqual(history['meals'][0]['pet_name'], 'Tabby')
            self.assertEqual(history['meals'][0]['grams'], 10)
