"""One-shot Vision Duo feeding, independent of scheduled meals."""
from __future__ import annotations

import asyncio
import json
from time import monotonic, time
from uuid import uuid4

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError


def _manual_output(records, since, left, right):
    """Only count a fresh, matching manual delivery, not a scheduled feed or eating visit."""
    for day in records:
        for record in day.get("workRecords", []):
            if (record.get("type") != "GRAIN_OUTPUT_SUCCESS"
                    or record.get("eventType") != "DOUBLE_BOWL_GRAIN_SUCCESS"
                    or (record.get("recordTime") or 0) < since):
                continue
            try:
                params = json.loads(record["params"])
                if (params["mode"] == "{MANUAL_MODE}" and int(params["leftGrain"]) == left
                        and int(params["rightGrain"]) == right):
                    return True
            except (TypeError, KeyError, ValueError):
                continue
    return False


class DuoFeed:
    """Serialize requests and protect against double taps across clients."""

    def __init__(self, monitor):
        self.monitor = monitor
        self._lock = asyncio.Lock()
        self._next_allowed = 0

    async def limits(self):
        info = await self.monitor.api.device_data_real_info(self.monitor.serial)
        if not (info.get("online") is True and info.get("bowlMode") == "DOUBLE_BOWL"
                and info.get("runningState") == "IDLE" and info.get("weightState") == "NORMAL"
                and info.get("grainOutletState") is True):
            raise ServiceValidationError("Feeder not ready. Check connectivity, bowls, and outlet.")
        limits = [info.get(k) for k in ("leftMaxFeedable", "rightMaxFeedable", "maxFeedable", "maxGrainOut")]
        if any(type(n) is not int or n < 0 for n in limits):
            raise ServiceValidationError("Could not verify bowl capacity. Check the feeder.")
        left, right, both, maximum = limits
        if info.get("leftWarehouseSurplusGrain") is False:
            left = 0
        if info.get("rightWarehouseSurplusGrain") is False:
            right = 0
        total = min(both, maximum, left + right)
        if not total:
            raise ServiceValidationError("No capacity available. Check the hopper and bowls.")
        return {"left": min(left, total), "right": min(right, total), "total": total,
                "left_grams": info.get("leftRemainingGrain"), "right_grams": info.get("rightRemainingGrain")}

    async def dispense(self, left, right):
        if self._lock.locked() or monotonic() < self._next_allowed:
            raise ServiceValidationError("A feed was just requested. Check the bowls and wait one minute.")
        if not left + right:
            raise ServiceValidationError("Choose at least one portion.")
        async with self._lock:
            limits = await self.limits()
            if left > limits["left"] or right > limits["right"] or left + right > limits["total"]:
                raise ServiceValidationError("The portions exceed current capacity. Refresh and review the bowls.")
            session = self.monitor.api.session
            serial = self.monitor.serial
            since = int(time() * 1000)
            # Start the hold even if the POST times out: delivery may have occurred.
            self._next_allowed = monotonic() + 60
            try:
                await session.post("/device/device/manualFeeding", json={
                    "deviceSn": serial, "requestId": uuid4().hex,
                    "grainNum": left + right, "leftGrainNum": left, "rightGrainNum": right,
                }, retry_server_errors=False, retry_auth=False, allow_redirects=False)
            except (ClientError, TimeoutError, HomeAssistantError) as err:
                raise HomeAssistantError("Delivery uncertain. Check the bowls before another request.") from err

            confirmed = False
            for delay in (3, 5, 8):
                await asyncio.sleep(delay)
                try:
                    records = await session.post("/device/workRecord/list", expect_list=True, json={
                        "deviceSn": serial, "type": ["GRAIN_OUTPUT_SUCCESS"], "size": 10,
                        "startTime": since, "endTime": int(time() * 1000),
                    })
                except (ClientError, TimeoutError, HomeAssistantError):
                    break
                if _manual_output(records, since, left, right):
                    confirmed = True
                    break
            await self.monitor.async_request_refresh()
            return {"confirmed": confirmed, "left": left, "right": right}
