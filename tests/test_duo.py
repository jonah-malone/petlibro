"""Duo hardware state and maintenance without food or camera commands."""
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.petlibro.api import PetLibroAPI
from custom_components.petlibro.duo import DuoMonitor


class TestDuo(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        hass = HomeAssistant(directory.name)
        self.info = dict(online=True, bowlMode="DOUBLE_BOWL", weightState="NORMAL",
                         leftRemainingGrain=0, rightRemainingGrain=17, warehouseSurplusGrain="GOOD",
                         remainingCleaningDays=0, remainingDesiccantDays=2)
        self.commands = []

        async def request(method, path, *, json, expect_list=False):
            self.assertEqual(json['deviceSn'], 'duo')
            if path == '/data/data/realInfo':
                return self.info
            if path == '/device/workRecord/list':
                return []
            self.commands.append(path)
            if path == '/device/device/machineCleaningReset':
                self.info['remainingCleaningDays'] = 30
            elif path == '/device/device/desiccantReset':
                self.info['remainingDesiccantDays'] = 14
            else:
                self.fail(f'Unexpected feeder command: {path}')
            return {}

        api = PetLibroAPI(None, 'UTC', 'US', 'user', 'password')
        entry = SimpleNamespace(entry_id='sample', title='sample', pref_disable_polling=False, async_on_unload=Mock())
        api.session.request = request
        self.info.update(leftRemainingGrainNum=0, rightRemainingGrainNum=0)
        self.monitor = DuoMonitor(SimpleNamespace(hass=hass, entry=entry, api=api), 'duo', 'Feeder')
        self.sensors = {s.entity_description.key: s for s in self.monitor.sensors()}
        self.buttons = {b.entity_description.key: b for b in self.monitor.buttons()}
        await self.monitor.async_refresh()

    async def test_empty_bowl_and_bad_readings(self):
        self.assertEqual(self.sensors['leftRemainingGrain'].native_value, 0)
        self.assertEqual(self.sensors['rightRemainingGrain'].native_value, 17)
        self.assertEqual(self.sensors['hopper'].native_value, 'good')
        self.info.update(leftWarehouseSurplusGrain=False, rightRemainingGrain=False, leftRemainingGrain=-1)
        await self.monitor.async_refresh()
        self.assertEqual(self.sensors['hopper'].native_value, 'left low')
        self.assertIsNone(self.sensors['rightRemainingGrain'].native_value)
        self.assertIsNone(self.sensors['leftRemainingGrain'].native_value)
        self.info.update(weightState='ERROR', leftRemainingGrain=5)
        await self.monitor.async_refresh()
        self.assertIsNone(self.sensors['leftRemainingGrain'].native_value)
        self.assertEqual(self.sensors['remainingCleaningDays'].native_value, 0)
        self.info.update(online=False)
        await self.monitor.async_refresh()
        self.assertEqual(self.sensors['hopper'].native_value, 'offline')
        self.assertIsNone(self.sensors['remainingCleaningDays'].native_value)
        for button in self.buttons.values():
            with self.assertRaises(HomeAssistantError):
                await button.async_press()
        self.assertEqual(self.commands, [])

    async def test_resets_are_independent(self):
        self.monitor.async_request_refresh = AsyncMock(side_effect=self.monitor.async_refresh)
        await self.buttons['cleaning'].async_press()
        self.assertEqual(self.sensors['remainingCleaningDays'].native_value, 30)
        self.assertEqual(self.sensors['remainingDesiccantDays'].native_value, 2)
        await self.buttons['desiccant'].async_press()
        self.assertEqual(self.sensors['remainingDesiccantDays'].native_value, 14)
        self.assertEqual(self.commands, ['/device/device/machineCleaningReset', '/device/device/desiccantReset'])
