"""Local video for Granary Smart Camera feeders and opt-in Vision Duo monitors.

By default the stream comes from a local go2rtc process running the clean-room
``petlibro://`` LAN transport (see go2rtc.py): no PETLIBRO account, vendor SDK,
or add-on is needed. The feeder's IP is taken from the ``camera_host`` option,
then from any device tracker reporting the feeder's MAC address, and otherwise
discovered by camera UID on Home Assistant's local network.

Users who already run their own bridge can set ``camera_stream_url`` instead.
"""
from __future__ import annotations

import asyncio
import logging

from aiohttp import ClientError, ClientTimeout

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_CAMERA_HOST, CONF_CAMERA_STREAM_URL, DOMAIN, IntegrationSetting
from .devices.feeders.granary_smart_camera_feeder import GranarySmartCameraFeeder
from .entity import PetLibroEntity, PetLibroEntityDescription
from .go2rtc import Go2rtcRunner, Go2rtcUnavailable, petlibro_source
from .hub import PetLibroHub

_LOGGER = logging.getLogger(__name__)

CAMERA_DESCRIPTION = PetLibroEntityDescription[GranarySmartCameraFeeder](
    key="camera",
    translation_key="camera",
    name=None,  # take the device name
)


class _LocalStream:
    """Share the LAN process between viewers and Home Assistant's recorder."""

    def _setup_stream(self, runner, stream_url, host, serial, uid, mac, *, audio):
        self._runner = runner
        self._stream_url = stream_url
        self._host = host
        self._serial = serial
        self._uid = uid
        self._mac = mac
        self._audio = audio

    def _resolve_host(self) -> str | None:
        if self._host:
            return self._host
        mac = (self._mac or "").lower()
        if mac:
            for state in self.hass.states.async_all("device_tracker"):
                if str(state.attributes.get("mac", "")).lower() == mac:
                    if ip := state.attributes.get("ip"):
                        return str(ip)
        return None  # let go2rtc discover the camera by UID

    async def stream_source(self) -> str | None:
        """Return the RTSP URL of the live stream."""
        if not self.available:
            return None
        if self._stream_url:
            return self._stream_url
        if self._runner is None or not self._uid:
            return None
        source = petlibro_source(self._uid, self._resolve_host(), audio=self._audio)
        try:
            return await self._runner.async_ensure_stream(self._serial, source)
        except Go2rtcUnavailable as err:
            _LOGGER.error("Camera stream is unavailable: %s", err)
            return None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a still frame from the live stream."""
        if self._runner is None or await self.stream_source() is None:
            return None
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                self._runner.frame_url(self._serial), timeout=ClientTimeout(total=30)
            ) as resp:
                if resp.status == 200:
                    return await resp.read()
                _LOGGER.debug("Snapshot for %s failed: HTTP %s", self.device.name, resp.status)
        except (ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Snapshot for %s failed: %s", self.device.name, err)
        return None


class PetLibroCamera(_LocalStream, PetLibroEntity[GranarySmartCameraFeeder], Camera):
    """Live view of a Granary Smart Camera Feeder."""

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, device, hub, runner, stream_url, host):
        PetLibroEntity.__init__(self, device, hub, CAMERA_DESCRIPTION)
        Camera.__init__(self)
        self._setup_stream(runner, stream_url, host, device.serial, device.camera_id, device.mac, audio=True)

    @property
    def available(self) -> bool:
        return super().available and self.device.enable_camera


class _DuoCamera(_LocalStream, CoordinatorEntity, Camera):
    """Share the monitor's identity, never expose the camera UID as an attribute."""

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_has_entity_name = True
    _attr_name = "Camera"

    def __init__(self, monitor, runner, host, uid, mac):
        CoordinatorEntity.__init__(self, monitor)
        Camera.__init__(self)
        self._attr_unique_id = f"{monitor.serial}-monitor-camera"
        self._attr_device_info = monitor.device
        self._setup_stream(runner, None, host, monitor.serial, uid, mac, audio=False)

    @property
    def available(self) -> bool:
        return super().available and (self.coordinator.data or {}).get("camera_enabled") is True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up PETLIBRO cameras from a config entry."""
    hub: PetLibroHub = hass.data[DOMAIN].get(entry.entry_id)
    if not hub:
        _LOGGER.error("Hub not found for entry: %s", entry.entry_id)
        return

    feeders = [
        device
        for device in hub.devices.values()
        if isinstance(device, GranarySmartCameraFeeder)
    ]
    duos = [m for m in hub.duo_monitors if m.serial in hub.duo_cameras]
    if not feeders and not duos:
        return

    stream_url = (entry.options.get(CONF_CAMERA_STREAM_URL) or "").strip() or None
    host = (entry.options.get(CONF_CAMERA_HOST) or "").strip() or None
    enabled = entry.options.get(IntegrationSetting.CAMERA_STREAM, IntegrationSetting.CAMERA_STREAM.default)
    if not enabled:
        duos = []
    if not duos and not (feeders and (stream_url or enabled)):
        _LOGGER.debug("Camera streaming is disabled in the integration settings")
        return

    runner: Go2rtcRunner | None = None
    if duos or not stream_url:
        runner = Go2rtcRunner(hass, entry.entry_id)

        async def _async_stop(_event: Event | None = None) -> None:
            await runner.async_stop()

        entry.async_on_unload(_async_stop)
        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))
        entry.async_create_background_task(
            hass, _async_prepare(runner), "petlibro go2rtc download"
        )

    cameras = [PetLibroCamera(device, hub, runner if not stream_url else None, stream_url, host)
               for device in feeders]
    cameras.extend(_DuoCamera(m, runner, host, *hub.duo_cameras[m.serial]) for m in duos)
    async_add_entities(cameras)


async def _async_prepare(runner: Go2rtcRunner) -> None:
    try:
        await runner.async_prepare()
    except Go2rtcUnavailable as err:
        _LOGGER.error("Camera streaming is unavailable: %s", err)
