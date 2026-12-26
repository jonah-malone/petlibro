"""Video stays off for a disabled camera and never requests Duo audio."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from homeassistant.core import HomeAssistant

from custom_components.petlibro.camera import _DuoCamera, async_setup_entry
from custom_components.petlibro.duo import _readings


class TestDuoCamera(IsolatedAsyncioTestCase):
    async def test_privacy_and_private_transport(self):
        monitor = SimpleNamespace(serial='duo', device={}, last_update_success=True,
                                  data=None, async_request_refresh=AsyncMock())
        runner = SimpleNamespace(async_ensure_stream=AsyncMock(return_value='rtsp://127.0.0.1:1234/duo'))
        camera = _DuoCamera(monitor, runner, '192.0.2.5', 'private-id', '')
        for flags in ({}, {'cameraSwitch': True, 'enableCamera': False},
                      {'cameraSwitch': False, 'enableCamera': True}):
            monitor.data = _readings(dict(online=True, **flags))
            self.assertIsNone(await camera.stream_source())
        runner.async_ensure_stream.assert_not_awaited()
        monitor.data = _readings(dict(online=True, cameraSwitch=True, enableCamera=True))
        self.assertEqual(await camera.stream_source(), 'rtsp://127.0.0.1:1234/duo')
        runner.async_ensure_stream.assert_awaited_once_with(
            'duo', 'petlibro://192.0.2.5?uid=private-id&quality=hd&audio=0')
        self.assertNotIn('private-id', str(camera.extra_state_attributes))

    async def test_opt_out(self):
        hass = HomeAssistant('/tmp')
        monitor = SimpleNamespace(serial='duo')
        hass.data['petlibro'] = {'example': SimpleNamespace(
            devices={}, duo_monitors=[monitor], duo_cameras={'duo': ('private-id', '')})}
        add = Mock()
        await async_setup_entry(hass, SimpleNamespace(entry_id='example', options={'camera_stream': False}), add)
        add.assert_not_called()
