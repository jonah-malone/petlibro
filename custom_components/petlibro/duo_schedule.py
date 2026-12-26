"""Date-scoped Granary Duo schedule edits, separate from legacy feeder plans."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from aiohttp import ClientError
import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN

GET = "get_duo_schedule"
EDIT = "edit_duo_schedule"
LIMITS = "get_duo_feed_limits"
FEED = "feed_duo"
_CALENDAR = "/device/feeding/plan/calendar/"
_CLOCK = vol.Match(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_BASE = {vol.Required("feeder"): cv.entity_id, vol.Optional("date"): cv.date}


def _integer(value):
    if type(value) is not int:
        raise vol.Invalid("Expected a whole number")
    return value


_PORTIONS = vol.All(_integer, vol.Range(min=0))
_FEED = vol.Schema({
    vol.Required("feeder"): cv.entity_id,
    vol.Required("left"): _PORTIONS, vol.Required("right"): _PORTIONS,
    vol.Required("confirm"): vol.All(bool, vol.IsTrue()),
})
_EDIT = vol.Schema({
    vol.Required("feeder"): cv.entity_id, vol.Required("date"): cv.date,
    vol.Required("revision"): cv.string,
    vol.Required("scope"): vol.In(("once", "following", "skip", "resume")),
    vol.Optional("time"): _CLOCK,
    vol.Optional("label"): vol.All(str, vol.Length(max=32)),
    vol.Optional("left"): _PORTIONS, vol.Optional("right"): _PORTIONS,
    vol.Optional("days"): vol.All([vol.All(_integer, vol.Range(min=1, max=7))],
                                  vol.Length(min=1, max=7), vol.Unique()),
})


def _revision(plan):
    # A series can acquire a different planId on each update. Never address a
    # stale row by its label, position, or original ID alone.
    return sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def _days(plan):
    return json.loads(plan["repeatDay"] or "[]")


def _view(plan):
    return {
        "revision": _revision(plan), "time": plan["executionTime"], "label": plan["label"],
        "left": plan["leftGrainNum"], "right": plan["rightGrainNum"],
        "days": _days(plan), "enabled": plan["enable"], "override": plan["isOverride"],
        "following": plan["isRepeat"] and not plan["isOverride"] and not plan["endExecutionDay"],
    }


class DuoSchedule:
    def __init__(self, monitor):
        self.monitor = monitor
        self._lock = asyncio.Lock()
        self.revision = 0

    async def today(self):
        """Only the current-day endpoint reports execution and skip state."""
        async with self._lock:
            data = await self.monitor.api.session.post(
                _CALENDAR + "today", json={"deviceSn": self.monitor.serial}
            )
        if not isinstance(data, dict) or not isinstance(data.get("plans"), list):
            raise HomeAssistantError("Missing Duo execution status")
        return [] if data.get("allSkipped") else data["plans"]

    async def _read(self, day):
        response = await self.monitor.api.session.post(_CALENDAR + "list", json={
            "deviceSn": self.monitor.serial, "executionDay": day.isoformat(),
        })
        if not isinstance(response, dict) or not isinstance(response.get("plans"), list):
            raise HomeAssistantError("PETLIBRO did not return a calendar. Refresh before editing.")
        plans = response["plans"]
        for p in plans:
            if (not isinstance(p, dict) or p.get("executionDay") != day.isoformat() or not p.get("planId")
                    or not isinstance(p.get("petIds"), list)
                    or any(type(p.get(k)) is not int for k in ("leftGrainNum", "rightGrainNum", "grainNum"))
                    or p["leftGrainNum"] + p["rightGrainNum"] != p["grainNum"]):
                raise HomeAssistantError("Incomplete or inconsistent Duo meal. No changes sent.")
        return sorted(plans, key=lambda p: p["executionTime"])

    async def execute(self, request):
        async with self._lock:
            info = await self.monitor.api.device_data_real_info(self.monitor.serial)
            if not info.get("timezone") or info.get("bowlMode") != "DOUBLE_BOWL":
                raise ServiceValidationError("Expected a dual-bowl feeder with a configured time zone.")
            zone = ZoneInfo(info["timezone"])
            now = dt_util.now(zone)
            day = request.get("date", now.date())
            plans = await self._read(day)
            active = info.get("online") is True and info.get("feedingMode") == "PLAN"
            limit = info.get("maxGrainOut")
            if "scope" in request:
                if not active or type(limit) is not int or limit < 1:
                    raise ServiceValidationError("The feeder must be online in Feeding Plan mode.")
                try:
                    plans = await self._edit(request, plans, day, dt_util.now(zone), limit)
                finally:
                    self.revision += 1
            return {"date": day.isoformat(), "today": now.date().isoformat(), "timezone": zone.key,
                    "active": active, "limit": limit, "plans": [_view(p) for p in plans]}

    async def _edit(self, req, plans, day, now, limit):
        old = next((p for p in plans if _revision(p) == req["revision"]), None)
        if old is None:
            raise ServiceValidationError("This meal changed. Refresh and review the current schedule.")
        scope = req["scope"]
        current = _view(old)
        clock = req.get("time", current["time"])
        cutoff = (now + timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M")
        if f"{day} {min(clock, current['time'])}" <= cutoff:
            raise ServiceValidationError("Choose an upcoming meal and time more than two minutes away.")
        payload = {"deviceSn": self.monitor.serial, "planId": old["planId"]}
        expected = {key: current[key] for key in ("time", "left", "right", "label", "enabled", "days")}
        if scope in ("skip", "resume"):
            if any(k in req for k in ("label", "time", "left", "right", "days")):
                raise ServiceValidationError("Skip or restore a meal separately from editing it.")
            route = "enable"
            expected["enabled"] = scope == "resume"
            payload.update(executionDay=day.isoformat(), enable=expected["enabled"])
        else:
            if not current["enabled"]:
                raise ServiceValidationError("Restore this skipped meal before editing it.")
            if scope == "following" and not current["following"]:
                raise ServiceValidationError("Select an occurrence of the current series without an override.")
            if "days" in req and scope != "following":
                raise ServiceValidationError("Weekdays can only change on a recurring edit.")
            if any(p is not old and p["executionTime"] == clock for p in plans):
                raise ServiceValidationError("Another meal already uses that time.")
            expected.update({k: req[k] for k in ("time", "left", "right", "label") if k in req})
            if "days" in req and set(req["days"]) != set(current["days"]):
                expected["days"] = req["days"]
            count = expected["left"] + expected["right"]
            if not 1 <= count <= limit:
                raise ServiceValidationError(f"Choose 1–{limit} total portions across both bowls.")
            route = "update"
            payload["startExecutionDay" if scope == "following" else "executionDay"] = day.isoformat()
            payload.update(executionTime=clock, grainNum=count, leftGrainNum=expected["left"],
                           rightGrainNum=expected["right"], label=expected["label"], petIds=old["petIds"],
                           repeatDay=old["repeatDay"] if expected["days"] == current["days"]
                           else json.dumps(expected["days"], separators=(",", ":")))
        if all(current[k] == value for k, value in expected.items()):
            raise ServiceValidationError("No schedule changes to save.")

        # A recurring write splits the series. Never retry a possibly accepted
        # mutation or assume the resulting plan has the old ID.
        try:
            await self.monitor.api.session.post(_CALENDAR + route, json=payload, retry_server_errors=False)
            after = await self._read(day)
            check = after
            removed = scope == "following" and day.isoweekday() not in expected["days"]
            if len(after) != len(plans) - int(removed) or any(
                p not in after for p in plans if p is not old
            ):
                raise HomeAssistantError("Unexpected change to the rest of the calendar.")
            if removed:
                offset = min((d - day.isoweekday()) % 7 for d in expected["days"])
                check = await self._read(day + timedelta(days=offset))
            matches = [p for p in check if p["executionTime"] == expected["time"]
                       and (scope == "following" or p["planId"] == old["planId"])]
            if len(matches) == 1:
                actual = _view(matches[0])
                if (all(actual[k] == v for k, v in expected.items() if k != "days")
                        and set(actual["days"]) == set(expected["days"])
                        and matches[0]["petIds"] == old["petIds"]
                        and (scope != "once" or actual["override"])
                        and (scope != "following" or (
                            actual["following"] and matches[0]["startExecutionDay"] == day.isoformat()
                        ))):
                    return after
        except (HomeAssistantError, ClientError, TimeoutError) as err:
            raise HomeAssistantError("Save not confirmed. Reload the schedule before trying again.") from err
        raise HomeAssistantError("The calendar differs from your edit. Reload before trying again.")


def register_duo_services(hass):
    async def handle(call: ServiceCall):
        entity_id = call.data["feeder"]
        if user_id := call.context.user_id:
            user = await hass.auth.async_get_user(user_id)
            policy = POLICY_CONTROL if call.service in (EDIT, FEED) else POLICY_READ
            if not user or not user.permissions.check_entity(entity_id, policy):
                raise Unauthorized(entity_id=entity_id)
        entity = er.async_get(hass).async_get(entity_id)
        hub = hass.data[DOMAIN].get(entity.config_entry_id) if entity else None
        if hub and entity.platform == DOMAIN:
            for monitor in hub.duo_monitors:
                if entity.unique_id == f"{monitor.serial}-monitor-hopper":
                    if call.service == LIMITS:
                        return await monitor.feed.limits()
                    if call.service == FEED:
                        return await monitor.feed.dispense(call.data["left"], call.data["right"])
                    return await monitor.schedule.execute(call.data)
        raise ServiceValidationError("Select the Granary Duo hopper sensor.")

    for name, schema in ((GET, vol.Schema(_BASE)), (EDIT, _EDIT),
                         (LIMITS, vol.Schema({vol.Required("feeder"): cv.entity_id})), (FEED, _FEED)):
        hass.services.async_register(DOMAIN, name, handle, schema=schema, supports_response=SupportsResponse.ONLY)
