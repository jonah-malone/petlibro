"""Offline checks for Duo history, calendar and persistence."""
from datetime import datetime
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.petlibro.duo import DuoMonitor


class TestDuoDispenses(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.info = dict(online=True, feedingMode='PLAN', timezone='America/New_York', bowlMode='DOUBLE_BOWL')
        self.entry = SimpleNamespace(entry_id='sample', title='sample', pref_disable_polling=False,
                                     async_on_unload=Mock())
        api = SimpleNamespace(device_data_real_info=AsyncMock(return_value=self.info),
                              session=SimpleNamespace(post=self.post))
        self.hub = SimpleNamespace(hass=HomeAssistant(directory), entry=self.entry, api=api)
        self.now = datetime.fromisoformat('2026-12-26T12:12:00-05:00').timestamp()
        self.clock = self.enterContext(patch('custom_components.petlibro.duo_faults.time', return_value=self.now))
        self.plan = dict(executionTime='12:00', planId=3,
                         state=0, actualExecutionTime=None, isOverride=False, leftGrainNum=1,
                         rightGrainNum=1, grainNum=2, petIds=[])
        self.plans = []
        self.records = []
        self.calendar_calls = 0
        self.restart()

    def restart(self):
        self.monitor = DuoMonitor(self.hub, 'duo', 'Feeder')
        self.sensor = next(s for s in self.monitor.sensors() if s.entity_description.key == 'last_dispense')

    async def post(self, path, *, json, expect_list=False):
        if path.endswith('/calendar/today'):
            self.calendar_calls += 1
            return {'plans': self.plans}
        if self.records is None:
            raise HomeAssistantError('History unavailable')
        return [{'workRecords': self.records}]

    def success(self, seconds_ago):
        return dict(type='GRAIN_OUTPUT_SUCCESS', eventType='DOUBLE_BOWL_GRAIN_SUCCESS',
                    recordTime=int((self.now - seconds_ago) * 1000))

    async def test_fault_restored_and_cleared_only_by_later_delivery(self):
        failure = dict(type='GRAIN_OUTPUT_FAILED', eventType='GRAIN_FAILED_DUE_ZERO_GRAIN',
                       content='Expected servings not detected.', params=None, recordTime=int((self.now-5)*1000))
        self.records = [self.success(20), failure]
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.native_value, 'failed')
        attrs = self.sensor.extra_state_attributes
        self.assertTrue(attrs['fault'])
        self.assertEqual(attrs['reason'], failure['content'])
        self.records = None
        self.restart()
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.extra_state_attributes, attrs)
        self.records = [self.success(10)]
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.native_value, 'failed')
        self.records = [failure, self.success(1)]
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.native_value, 'success')
        self.assertFalse(self.sensor.extra_state_attributes['fault'])

    async def test_grace_miss_and_late_delivery(self):
        self.plans = [self.plan]
        self.clock.return_value = self.now - 360
        await self.monitor.async_refresh()
        self.assertIsNone(self.sensor.native_value)
        self.clock.return_value = self.now
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.native_value, 'missed')
        self.assertEqual(self.sensor.extra_state_attributes['timestamp'], '2026-12-26T17:00:00+00:00')
        self.records = [self.success(600)]
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.native_value, 'success')

    async def test_do_not_infer_misses(self):
        for change in (dict(isOverride=True), dict(state=4), dict(state=None),
                       dict(actualExecutionTime=123), dict(executionTime='11:00'), dict(executionTime='14:00')):
            self.plans = [{**self.plan, **change}]
            self.monitor.schedule.revision += 1
            await self.monitor.async_refresh()
            self.assertIsNone(self.sensor.native_value, change)
        self.plans = [self.plan]
        self.records = None
        self.monitor.schedule.revision += 1
        await self.monitor.async_refresh()
        self.assertIsNone(self.sensor.native_value)
        self.records = [self.success(780)]
        self.monitor.schedule.revision += 1
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.native_value, 'success')

    async def test_next_meal_cache_edits_and_offline(self):
        self.plans = [dict(self.plan, executionTime='12:15', state=4),
                      dict(self.plan, executionTime='13:00', isOverride=True)]
        await self.monitor.async_refresh()
        await self.monitor.async_refresh()
        self.assertEqual(self.calendar_calls, 1)
        self.assertEqual(self.sensor.extra_state_attributes['next_meal'], '2026-12-26T13:00:00-05:00')
        self.plans[-1]['executionTime'] = '13:30'
        self.monitor.schedule.revision += 1
        await self.monitor.async_refresh()
        self.assertEqual(self.sensor.extra_state_attributes['next_meal'], '2026-12-26T13:30:00-05:00')
        self.info['online'] = False
        self.plans = [self.plan]
        await self.monitor.async_refresh()
        self.assertIsNone(self.sensor.extra_state_attributes['next_meal'])
        self.info['online'] = True
        await self.monitor.async_refresh()
        self.assertIsNone(self.sensor.native_value)
