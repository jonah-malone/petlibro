"""Granary 2 Vision Duo telemetry without camera access or feeding controls."""
from datetime import timedelta
import logging
from math import isfinite

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.components.sensor import SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.const import UnitOfMass, UnitOfTime
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, UPDATE_INTERVAL_SECONDS
from .duo_schedule import DuoSchedule
from .duo_feed import DuoFeed
from .duo_faults import DuoDispenses

_LOGGER = logging.getLogger(__name__)
_SENSORS = (
    SensorEntityDescription(key="hopper", name="Hopper", icon="mdi:grain"),
    SensorEntityDescription(key="last_dispense", name="Last dispense", icon="mdi:bowl-mix"),
    *(SensorEntityDescription(
        key=f"{side}RemainingGrain", name=f"{side.title()} bowl", icon="mdi:bowl",
        native_unit_of_measurement=UnitOfMass.GRAMS, state_class=SensorStateClass.MEASUREMENT,
    ) for side in ("left", "right")),
    SensorEntityDescription(key="remainingCleaningDays", name="Cleaning days",
                            icon="mdi:spray-bottle", native_unit_of_measurement=UnitOfTime.DAYS),
    SensorEntityDescription(key="remainingDesiccantDays", name="Desiccant days",
                            icon="mdi:water-off", native_unit_of_measurement=UnitOfTime.DAYS),
)
_BUTTONS = (
    ButtonEntityDescription(key="cleaning", name="Cleaning reset", icon="mdi:spray-bottle"),
    ButtonEntityDescription(key="desiccant", name="Desiccant reset", icon="mdi:water-off"),
)


def _readings(info: dict) -> dict:
    """Discard stale offline data and distinguish a real zero from a bad scale."""
    if info.get("online") is not True:
        return {"hopper": "offline" if info.get("online") is False else None}
    low = [side for side in ("left", "right") if info.get(f"{side}WarehouseSurplusGrain") is False]
    level = info.get("warehouseSurplusGrain")
    if low:
        level = "low" if len(low) == 2 else f"{low[0]} low"
    readings = {"hopper": level.lower() if isinstance(level, str) and level else None}
    if "enableCamera" in info:
        readings["camera_enabled"] = info.get("enableCamera") is True and info.get("cameraSwitch") is True
    scales_ok = info.get("bowlMode") == "DOUBLE_BOWL" and info.get("weightState") == "NORMAL"
    for key in ("remainingCleaningDays", "remainingDesiccantDays", "leftRemainingGrain", "rightRemainingGrain"):
        value = info.get(key)
        if type(value) not in (float, int) or not isfinite(value):
            continue
        if key.endswith("Grain") and (not scales_ok or value < 0):
            continue
        readings[key] = value
    return readings


class DuoMonitor(DataUpdateCoordinator):
    """Track hardware telemetry and dispense outcomes, independent of eating visits."""

    def __init__(self, hub, serial: str, name: str):
        super().__init__(hub.hass, _LOGGER, name=name, config_entry=hub.entry,
                         update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS), always_update=False)
        self.api = hub.api
        self.serial = serial
        self.schedule = DuoSchedule(self)
        self.dispenses = DuoDispenses(self)
        self.feed = DuoFeed(self)
        self.device = DeviceInfo(identifiers={(DOMAIN, serial)}, name=name,
                                 manufacturer="PETLIBRO", model="Granary 2 Vision Duo")

    async def _async_update_data(self):
        try:
            info = await self.api.device_data_real_info(self.serial)
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err
        if not isinstance(info, dict) or type(info.get("online")) is not bool:
            raise UpdateFailed("Missing feeder status")
        await self.dispenses.poll(info)
        return {**_readings(info), "last_dispense": self.dispenses.latest,
                "next_meal": self.dispenses.next_meal}

    def sensors(self):
        return [_DuoSensor(self, description) for description in _SENSORS]

    def buttons(self):
        return [_DuoReset(self, description) for description in _BUTTONS]


class _DuoEntity(CoordinatorEntity[DuoMonitor]):
    _attr_has_entity_name = True

    def __init__(self, monitor, description):
        super().__init__(monitor)
        self.entity_description = description
        self._attr_unique_id = f"{monitor.serial}-monitor-{description.key}"
        self._attr_device_info = monitor.device


class _DuoSensor(_DuoEntity, SensorEntity):
    @property
    def native_value(self):
        value = (self.coordinator.data or {}).get(self.entity_description.key)
        if self.entity_description.key == "last_dispense" and value:
            return value.status
        return value

    @property
    def extra_state_attributes(self):
        if self.entity_description.key != "last_dispense":
            return None
        data = self.coordinator.data or {}
        outcome = data.get("last_dispense")
        return {**(outcome.attributes if outcome else {}), "next_meal": data.get("next_meal")}


class _DuoReset(_DuoEntity, ButtonEntity):
    @property
    def available(self):
        data = self.coordinator.data
        return super().available and data is not None and data.get("hopper") != "offline"

    async def async_press(self):
        monitor = self.coordinator
        if not self.available:
            raise HomeAssistantError("Feeder unavailable")
        if self.entity_description.key == "cleaning":
            await monitor.api.set_cleaning_reset(monitor.serial)
        else:
            await monitor.api.set_desiccant_reset(monitor.serial)
        await monitor.async_request_refresh()
