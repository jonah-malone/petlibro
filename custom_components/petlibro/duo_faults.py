"""Track confirmed Duo output independently of eating visits and command acceptance."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import logging
from time import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)
_MINUTE = 60_000
_GRACE = 10 * _MINUTE
_LOOKBACK = 30 * _MINUTE


@dataclass(frozen=True)
class Dispense:
    when: int
    status: str
    reason: str

    @property
    def attributes(self):
        return {
            'timestamp': datetime.fromtimestamp(self.when / 1000, timezone.utc).isoformat(),
            'reason': self.reason, 'event_id': f'{self.status}:{self.when}',
            'fault': self.status != 'success',
        }


async def outputs(monitor, since, until):
    days = await monitor.api.session.post('/device/workRecord/list', expect_list=True, json={
        'deviceSn': monitor.serial, 'type': ['GRAIN_OUTPUT_SUCCESS', 'GRAIN_OUTPUT_FAILED'],
        'size': 10, 'startTime': since, 'endTime': until,
    })
    records = []
    for day in days:
        if not isinstance(day, dict) or not isinstance(day.get('workRecords'), list):
            raise HomeAssistantError('Incomplete feeder history')
        for record in day['workRecords']:
            when = record.get('recordTime') if isinstance(record, dict) else None
            if type(when) is not int:
                raise HomeAssistantError('Invalid feeder history timestamp')
            if not since <= when <= until:
                continue
            if record.get('type') == 'GRAIN_OUTPUT_FAILED':
                reason = record.get('content')
                outcome = Dispense(when, 'failed', reason.strip() if isinstance(reason, str) and reason.strip()
                                    else 'Feeder reported a food dispensing error.')
            elif (record.get('type') == 'GRAIN_OUTPUT_SUCCESS'
                  and record.get('eventType') == 'DOUBLE_BOWL_GRAIN_SUCCESS'):
                outcome = Dispense(when, 'success', 'Feeder confirmed food delivery.')
            else:
                raise HomeAssistantError('Unexpected feeder output record')
            records.append((outcome, record.get('params')))
    records.sort(key=lambda pair: (pair[0].when, pair[0].status == 'failed'), reverse=True)
    return records


class DuoDispenses:
    def __init__(self, monitor):
        self.monitor = monitor
        self._store = Store(monitor.hass, 1, f'petlibro.dispense.{monitor.serial}',
                            private=True, atomic_writes=True)
        self.latest = None
        self._next_calendar = 0
        self._loaded = False
        self._cache_key = None
        self._upcoming = []
        self.next_meal = None
        self._inactive = 0

    async def _restore(self):
        if not self._loaded:
            saved = await self._store.async_load()
            if saved and self.latest is None:
                self.latest = Dispense(**saved)
            self._loaded = True

    async def record(self, outcome):
        await self._restore()
        if self.latest and (outcome.when < self.latest.when or (
                outcome.when == self.latest.when and (
                    self.latest.status != 'missed' or outcome.status == 'missed'))):
            return
        self.latest = outcome
        await self._store.async_save(asdict(outcome))

    async def poll(self, info):
        await self._restore()
        now = int(time() * 1000)
        self.next_meal = None
        active = (info.get('online') is True and info.get('feedingMode') == 'PLAN'
                  and info.get('bowlMode') == 'DOUBLE_BOWL' and info.get('timezone'))
        if not active:
            self._inactive = now
            self._cache_key = None
        if not info['online']:
            return
        try:
            records = await outputs(self.monitor, now - 1440 * _MINUTE, now)
        except (ClientError, TimeoutError, HomeAssistantError) as err:
            _LOGGER.debug('Could not check Duo output: %s', err)
            records = None
        if records:
            await self.record(records[0][0])
        if active:
            try:
                await self._calendar(now, ZoneInfo(info['timezone']), records is not None)
            except (ClientError, TimeoutError, HomeAssistantError, ZoneInfoNotFoundError,
                    KeyError, ValueError, TypeError) as err:
                _LOGGER.debug('Could not check Duo calendar: %s', err)

    async def _calendar(self, now, zone, history_known):
        schedule = self.monitor.schedule
        today = datetime.fromtimestamp(now / 1000, zone).date()
        key = (today, zone.key, schedule.revision)
        if self._cache_key != key or now >= self._next_calendar:
            earliest = max(self._inactive, now - _LOOKBACK)
            if self.latest:
                earliest = max(earliest, self.latest.when + _GRACE)
            upcoming = []
            missed = None
            for plan in await schedule.today():
                if (not isinstance(plan, dict) or type(plan.get('state')) is not int
                        or plan['state'] != 0 or 'actualExecutionTime' not in plan
                        or plan['actualExecutionTime'] is not None or plan['grainNum'] <= 0):
                    continue
                clock = datetime.strptime(plan['executionTime'], '%H:%M').time()
                due = datetime.combine(today, clock, zone)
                if due.utcoffset() != due.replace(fold=1).utcoffset():
                    continue  # Ambiguous or nonexistent local time at DST transition.
                when = int(due.timestamp() * 1000)
                if when > now:
                    upcoming.append((when, due.isoformat()))
                elif (history_known and plan.get('isOverride') is False
                      and earliest < when <= now - _GRACE and (not missed or when > missed.when)):
                    missed = Dispense(when, 'missed',
                                      f'No delivery recorded for the {clock:%H:%M} scheduled feed.')
            self._upcoming = sorted(upcoming)
            self._cache_key = key
            self._next_calendar = now + 5 * _MINUTE
            if missed:
                await self.record(missed)
        self.next_meal = next((iso for when, iso in self._upcoming if when > now), None)
