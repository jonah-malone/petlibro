"""Only send a confirmed, feasible manual feed once; distinguish acceptance from delivery."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import voluptuous as vol

from custom_components.petlibro.api import PetLibroAPI
from custom_components.petlibro.duo_feed import DuoFeed
from custom_components.petlibro.duo_schedule import _FEED


class TestDuoFeed(IsolatedAsyncioTestCase):
    def setUp(self):
        self.info = dict(online=True, bowlMode='DOUBLE_BOWL', runningState='IDLE', weightState='NORMAL',
                         grainOutletState=True, leftMaxFeedable=6, rightMaxFeedable=5,
                         maxFeedable=11, maxGrainOut=10)
        self.writes = []
        self.records = []
        self.status, self.code = 200, 0
        self.monitor = SimpleNamespace(api=PetLibroAPI(self, 'UTC', 'US', 'user', 'password'),
                                       serial='duo', async_request_refresh=AsyncMock())
        self.monitor.dispenses = AsyncMock()
        self.monitor.hass = Mock()
        self.feed = DuoFeed(self.monitor)
        self.enterContext(patch('custom_components.petlibro.duo_feed.asyncio.sleep', new_callable=AsyncMock))
        self.enterContext(patch('custom_components.petlibro.duo_feed.time', return_value=1000))

    @asynccontextmanager
    async def request(self, method, url, *, json, headers, allow_redirects=True):
        if url.endswith('/data/data/realInfo'):
            data = self.info
        elif url.endswith('/device/device/manualFeeding'):
            self.assertFalse(allow_redirects)
            self.writes.append(json)
            yield SimpleNamespace(status=self.status, json=AsyncMock(return_value={'code': self.code}))
            return
        else:
            self.assertTrue(url.endswith('/device/workRecord/list'))
            data = [{'workRecords': self.records}]
        yield SimpleNamespace(status=200, json=AsyncMock(return_value={'code': 0, 'data': data}))

    def output(self, left, right, mode='{MANUAL_MODE}', when=1000000):
        return dict(recordTime=when, type='GRAIN_OUTPUT_SUCCESS', eventType='DOUBLE_BOWL_GRAIN_SUCCESS',
                    params=json.dumps(dict(mode=mode, leftGrain=str(left), rightGrain=str(right))))

    async def test_single_bowl_delivery_and_duplicate_hold(self):
        self.records = [self.output(0, 2)]
        result = await self.feed.dispense(0, 2)
        self.assertTrue(result['confirmed'])
        with self.assertRaises(ServiceValidationError):
            await self.feed.dispense(0, 2)
        self.assertEqual(len(self.writes), 1)
        self.assertRegex(self.writes[0].pop('requestId'), r'^[0-9a-f]{32}$')
        self.assertEqual(self.writes[0], dict(deviceSn='duo', grainNum=2, leftGrainNum=0, rightGrainNum=2))

    async def test_unrelated_records_do_not_confirm(self):
        self.records = [self.output(2, 1, when=999999), self.output(2, 1, '{PLAN_MODE}'),
                        self.output(1, 2), {**self.output(2, 1), 'params': 'invalid'}]
        self.assertFalse((await self.feed.dispense(2, 1))['confirmed'])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0]['grainNum'], 3)

    async def test_fresh_failure_not_retried(self):
        self.records = [dict(type='GRAIN_OUTPUT_FAILED', eventType='GRAIN_FAILED_DUE_ZERO_GRAIN',
                             recordTime=1000000, params=None, content='Expected servings not detected.')]
        self.assertEqual(await self.feed.dispense(2, 1), dict(
            confirmed=False, left=2, right=1, failure='Expected servings not detected.'))
        self.assertEqual(len(self.writes), 1)
        self.monitor.dispenses.record.assert_awaited_once()
        self.monitor.hass.bus.async_fire.assert_called_once_with('petlibro_duo_manual_feed')

    async def test_stale_and_future_failure_not_attributed(self):
        self.records = [dict(type='GRAIN_OUTPUT_FAILED', recordTime=t) for t in (999999, 1000001)]
        self.assertEqual(await self.feed.dispense(1, 0), dict(confirmed=False, left=1, right=0))

    async def test_live_capacity_busy_and_offline(self):
        for portions in ((7, 0), (0, 6), (6, 5), (0, 0)):
            with self.assertRaises(ServiceValidationError):
                await self.feed.dispense(*portions)
        for change in (dict(online=False), dict(runningState='MANUAL_FEEDING'), dict(weightState='ERROR'),
                       dict(grainOutletState=False), dict(leftMaxFeedable=None), dict(rightWarehouseSurplusGrain=False)):
            with patch.dict(self.info, change), self.assertRaises(ServiceValidationError):
                await self.feed.dispense(1, 1)
        self.assertEqual(self.writes, [])

    async def test_no_replay_on_server_or_session_error(self):
        for self.status, self.code in ((500, 1), (200, 1009)):
            self.writes.clear()
            feed = DuoFeed(self.monitor)
            with self.assertRaisesRegex(HomeAssistantError, 'uncertain'):
                await feed.dispense(1, 0)
            with self.assertRaises(ServiceValidationError):
                await feed.dispense(1, 0)
            self.assertEqual(len(self.writes), 1)

        self.monitor.hass.bus.async_fire.assert_not_called()

    def test_require_confirmation_and_integer_counts(self):
        data = dict(feeder='sensor.hopper', left=1, right=0)
        with self.assertRaises(vol.Invalid):
            _FEED(data)
        for bad in (dict(confirm=False), dict(confirm='true'), dict(left=-1), dict(right=True), dict(left=1.5)):
            with self.assertRaises(vol.Invalid):
                _FEED({**data, 'confirm': True, **bad})
