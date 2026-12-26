"""Recorder-friendly meal totals and trends; individual records stay in the archive."""
from datetime import datetime, time

from homeassistant.components.sensor import (
    SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass,
)
from homeassistant.const import UnitOfMass, UnitOfTime
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import IntegrationSetting
from .meals import MealCoordinator

_TOTALS = (
    SensorEntityDescription(
        key="food_today", name="Food consumed today", icon="mdi:food-drumstick",
        native_unit_of_measurement=UnitOfMass.GRAMS, state_class=SensorStateClass.TOTAL,
    ),
    SensorEntityDescription(
        key="meals_today", name="Meals today", icon="mdi:counter",
        state_class=SensorStateClass.TOTAL,
    ),
    SensorEntityDescription(
        key="eating_seconds_today", name="Eating time today", icon="mdi:timer-outline",
        native_unit_of_measurement=UnitOfTime.SECONDS, state_class=SensorStateClass.TOTAL,
    ),
)
_PET_SENSORS = (
    *_TOTALS,
    SensorEntityDescription(
        key="last_meal", name="Last meal", device_class=SensorDeviceClass.TIMESTAMP,
    ),
    SensorEntityDescription(
        key="last_meal_amount", name="Last meal amount", icon="mdi:food-drumstick",
        native_unit_of_measurement=UnitOfMass.GRAMS, state_class=SensorStateClass.MEASUREMENT,
    ),
    *(SensorEntityDescription(
        key=f"mean_{days}", name=f"Average daily intake ({days}d)", icon="mdi:chart-line",
        native_unit_of_measurement=UnitOfMass.GRAMS, state_class=SensorStateClass.MEASUREMENT,
    ) for days in (7, 30)),
)


class MealSensor(CoordinatorEntity[MealCoordinator], SensorEntity):
    """Track one pet, or unidentified visits across the account's Vision feeders."""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"daily_grams"})

    def __init__(self, coordinator: MealCoordinator, pet, description: SensorEntityDescription):
        super().__init__(coordinator)
        self.entity_description = description
        self._pet_id = str(pet.id) if pet else None
        self._attr_unique_id = f"{coordinator.entry.entry_id}-{self._pet_id or 'unidentified'}-{description.key}"
        if pet:
            self._attr_device_info = DeviceInfo(identifiers=pet.device_identifiers, name=pet.name)
        else:
            self._attr_name = f"PETLIBRO unidentified {description.name.lower()}"

    @property
    def extra_state_attributes(self):
        if self._pet_id and self.entity_description.key == "food_today":
            return {"daily_grams": self.coordinator.daily_grams(self._pet_id)}
        return None

    @property
    def last_reset(self) -> datetime | None:
        if self.state_class == SensorStateClass.TOTAL and self.coordinator.today:
            return datetime.combine(self.coordinator.today, time.min, self.coordinator.tz)
        return None

    @property
    def native_value(self):
        coordinator = self.coordinator
        if coordinator.data is None:
            return None
        meals = coordinator.data.get(self._pet_id, ())
        key = self.entity_description.key
        if key == "food_today":
            return sum(meal.grams for meal in meals)
        if key == "meals_today":
            return len(meals)
        if key == "eating_seconds_today":
            return sum(meal.duration for meal in meals)
        if key.startswith("mean_"):
            return coordinator.average(self._pet_id, int(key.removeprefix("mean_")))
        last = meals[-1] if meals else coordinator.previous.get(self._pet_id)
        if last is None:
            return None
        if key == "last_meal":
            return datetime.fromtimestamp(last.timestamp / 1000, coordinator.tz)
        return last.grams


async def async_setup_meal_sensors(hub, async_add_entities) -> None:
    """A cloud outage must not prevent fountain or feeder setup."""
    hub.meals = coordinator = MealCoordinator(hub)
    await coordinator.async_refresh()
    sensors = [MealSensor(coordinator, pet, description)
               for pet in hub.pets.values() for description in _PET_SENSORS]
    if coordinator.option(IntegrationSetting.MEAL_KEEP_UNIDENTIFIED):
        sensors.extend(MealSensor(coordinator, None, description) for description in _TOTALS)
    async_add_entities(sensors)
