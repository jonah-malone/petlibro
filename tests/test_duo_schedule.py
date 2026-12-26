"""Duo calendar writes must not leak into other dates or replay after failures."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import voluptuous as vol

from custom_components.petlibro.api import PetLibroAPI
from custom_components.petlibro.duo_schedule import DuoSchedule, _EDIT


class TestDuoSchedule(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.day = date(2026, 12, 28)
        self.plan = dict(planId=20, executionTime='12:00', executionDay=self.day.isoformat(),
                         startExecutionDay='2026-12-25', endExecutionDay=None,
                         leftGrainNum=3, rightGrainNum=3, grainNum=6, label='Lunch',
                         repeatDay='[7,1,2,3,4,5,6]', isRepeat=True, isOverride=False,
                         enable=True, petIds=[42])
        self.info = dict(timezone='America/New_York', online=True, feedingMode='PLAN',
                         bowlMode='DOUBLE_BOWL', maxGrainOut=10)
        self.status = 200
        self.ignore = False
        self.api = PetLibroAPI(self, 'UTC', 'US', 'user', 'password')
        self.schedule = DuoSchedule(SimpleNamespace(api=self.api, serial='vision'))
        clock = patch('custom_components.petlibro.duo_schedule.dt_util.now',
                      return_value=datetime(2026, 12, 26, 14, tzinfo=timezone.utc))
        clock.start()
        self.addCleanup(clock.stop)
        self.original = (await self.schedule.execute({'date': self.day}))['plans'][0]

    @asynccontextmanager
    async def request(self, method, url, *, json: dict, headers):
        if url.endswith('/data/data/realInfo'):
            result = self.info
        elif url.endswith('/calendar/list'):
            result = self.calendar(json['executionDay'])
        else:
            self.calls.append((url.rsplit('/', 1)[-1], json))
            if self.status != 200:
                async def error():
                    return {'code': 123}
                yield SimpleNamespace(status=self.status, json=error)
                return
            if not self.ignore:
                self.apply(url, json)
            result = None

        async def success():
            return {'code': 0, 'data': result}
        yield SimpleNamespace(status=200, json=success)

    def calendar(self, day):
        if date.fromisoformat(day).isoweekday() not in json.loads(self.plan['repeatDay']):
            return {'plans': []}
        return {'plans': [{**self.plan, 'executionDay': day}]}

    def apply(self, url, data):
        self.assertEqual(data['deviceSn'], 'vision')
        self.assertEqual(data['planId'], self.plan['planId'])
        if url.endswith('/calendar/enable'):
            self.plan.update(enable=data['enable'], isOverride=True)
            return
        self.assertTrue(url.endswith('/calendar/update'))
        self.assertEqual(data['grainNum'], data['leftGrainNum'] + data['rightGrainNum'])
        self.assertNotEqual('executionDay' in data, 'startExecutionDay' in data)
        self.plan.update({k: v for k, v in data.items() if k in self.plan})
        if 'startExecutionDay' in data:
            self.plan['planId'] += 1
        else:
            self.plan['isOverride'] = True

    async def edit(self, scope='following', **fields):
        data = {'date': self.day, 'feeder': 'sensor.duo_hopper', 'scope': scope,
                'revision': self.original['revision'], **fields}
        return await self.schedule.execute(_EDIT(data))

    async def test_recurring_split_preserves_other_fields_and_rejects_stale_retry(self):
        result = await self.edit(right=2, time='12:15')
        saved = result['plans'][0]
        self.assertEqual((saved['time'], saved['left'], saved['right']), ('12:15', 3, 2))
        self.assertEqual(self.plan['grainNum'], 5)
        self.assertEqual(self.plan['petIds'], [42])
        self.assertEqual(self.plan['startExecutionDay'], '2026-12-28')
        self.assertNotEqual(saved['revision'], self.original['revision'])
        with self.assertRaises(ServiceValidationError):
            await self.edit(label='Stale')
        self.assertEqual(len(self.calls), 1)

    async def test_single_date_and_reverse_skip(self):
        result = await self.edit('once', label='Lunch HA')
        self.assertTrue(result['plans'][0]['override'])
        self.assertEqual(self.plan['startExecutionDay'], '2026-12-25')
        self.original = result['plans'][0]
        with self.assertRaises(ServiceValidationError):
            await self.edit(label='Not a regular meal')
        self.original = (await self.edit('skip'))['plans'][0]
        self.assertFalse(self.original['enabled'])
        self.assertTrue((await self.edit('resume'))['plans'][0]['enabled'])
        self.assertEqual([path for path, _ in self.calls], ['update', 'enable', 'enable'])

    async def test_removed_weekday_checks_next_included_day(self):
        result = await self.edit(days=[2, 4])
        self.assertEqual(result['plans'], [])
        next_day = await self.schedule.execute({'date': date(2026, 12, 29)})
        self.assertEqual(next_day['plans'][0]['days'], [2, 4])

    async def test_reject_unsafe_edits_before_write(self):
        for fields in ({'left': 8}, {'left': 0, 'right': 0}, {'time': '12:00'},
                       {'scope': 'once', 'days': [2]}, {'scope': 'skip', 'time': '13:00'},
                       {'date': date(2026, 12, 26), 'left': 2}):
            with self.assertRaises(ServiceValidationError):
                await self.edit(**fields)
        for fields in ({'days': []}, {'days': [1, 1]}, {'time': '24:30'}, {'left': 0.5}, {'right': -1}):
            with self.assertRaises(vol.Invalid):
                await self.edit(**fields)
        self.info['online'] = False
        with self.assertRaises(ServiceValidationError):
            await self.edit(left=1)
        self.assertEqual(self.calls, [])

    async def test_too_close_to_mealtime_or_past(self):
        for hour, minute in [(11, 58), (12, 5)]:
            with patch('custom_components.petlibro.duo_schedule.dt_util.now',
                       return_value=datetime(2026, 12, 28, hour, minute, tzinfo=timezone.utc)):
                with self.assertRaisesRegex(ServiceValidationError, 'upcoming'):
                    await self.edit(left=2)
        self.assertEqual(self.calls, [])

    async def test_unverified_write_never_replays(self):
        self.ignore = True
        with self.assertRaises(HomeAssistantError):
            await self.edit(left=2)
        self.status = 503
        with self.assertRaises(HomeAssistantError):
            await self.edit(right=2)
        self.assertEqual(len(self.calls), 2)
