"""Exercise PETLIBRO sign-in and expiry with controlled response ordering."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from homeassistant.const import CONF_API_TOKEN

from custom_components.petlibro.api import PetLibroAPI
from custom_components.petlibro.exceptions import PetLibroAPIError, PetLibroInvalidAuth


class TestSession(IsolatedAsyncioTestCase):
    def setUp(self):
        self.entry = SimpleNamespace(
            data={CONF_API_TOKEN: "expired", "region": "US"},
            async_create_background_task=lambda hass, coro, name: asyncio.create_task(coro),
        )
        self.config_entries = self
        self.saved = []
        self.requests = []
        self.logins = 0
        self.login_response = {"code": 0, "data": {"token": "replacement"}}
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.late = asyncio.Event()
        self.release_late = asyncio.Event()
        self.api = self.client()

    def client(self):
        return PetLibroAPI(self, "UTC", "US", "user", "password", config_entry=self.entry, hass=self)

    def async_update_entry(self, entry, *, data):
        self.saved.append(data)
        entry.data = data

    @asynccontextmanager
    async def request(self, method, url, *, headers, **kwargs):
        path = url.rsplit("/", 1)[-1]
        token = headers.get("token")

        async def json():
            if path == "login":
                self.assertIsNone(token)
                self.logins += 1
                self.started.set()
                await self.release.wait()
                return self.login_response
            self.requests.append((path, token))
            if token != "replacement" or path == "rejected":
                if path == "late":
                    self.late.set()
                    await self.release_late.wait()
                return {"code": 1009}
            return {"code": 0, "data": [path]}

        yield SimpleNamespace(status=200, json=json)

    async def test_expiry_and_late_rejection_share_login_across_reload(self):
        session = self.api.session
        async with asyncio.timeout(3):
            late = asyncio.create_task(session.get("/late"))
            await self.late.wait()
            first = asyncio.create_task(session.post("/device"))
            await self.started.wait()
            during = asyncio.create_task(session.post("/meals", expect_list=True))
            self.release.set()
            self.assertEqual(await first, ["device"])
            self.assertEqual(await during, ["meals"])
            self.release_late.set()
            self.assertEqual(await late, ["late"])
        self.assertNotIn(("meals", "expired"), self.requests)
        self.assertEqual(self.saved, [{CONF_API_TOKEN: "replacement", "region": "US"}])
        self.assertEqual(await self.client().session.get("/fountain"), ["fountain"])
        self.assertEqual(self.requests[-1], ("fountain", "replacement"))
        self.assertEqual(self.logins, 1)

    async def test_cancelled_poll_does_not_cancel_shared_login(self):
        async with asyncio.timeout(3):
            poll = asyncio.create_task(self.api.list_devices())
            await self.started.wait()
            poll.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await poll
            self.release.set()
            self.assertEqual(await self.api.list_devices(), ["list"])
        self.assertEqual(self.logins, 1)

    async def test_failed_login_is_shared_but_next_poll_can_recover(self):
        self.login_response = {"code": 1102, "msg": "Invalid password"}
        self.release.set()
        async with asyncio.timeout(3):
            pending = asyncio.create_task(self.api.session.get("/late"))
            await self.late.wait()
            with self.assertRaises(PetLibroInvalidAuth):
                await self.api.list_devices()
            self.release_late.set()
            with self.assertRaises(PetLibroInvalidAuth):
                await pending
        self.assertEqual(self.logins, 1)
        self.assertEqual(self.saved, [])
        self.login_response = {"code": 0, "data": {"token": "replacement"}}
        self.assertEqual(await self.api.list_devices(), ["list"])
        self.assertEqual(self.logins, 2)

    async def test_rejected_retry_stops_after_one_login(self):
        self.release.set()
        with self.assertRaisesRegex(PetLibroAPIError, "1009"):
            await self.api.session.post("/rejected")
        self.assertEqual(self.requests, [("rejected", "expired"), ("rejected", "replacement")])
        self.assertEqual(self.logins, 1)

    async def test_credential_change_during_renewal_wins(self):
        async with asyncio.timeout(3):
            poll = asyncio.create_task(self.api.list_devices())
            await self.started.wait()
            self.entry.data = {CONF_API_TOKEN: "changed-account"}
            self.release.set()
            with self.assertRaisesRegex(PetLibroAPIError, "Account changed"):
                await poll
        self.assertEqual(self.entry.data[CONF_API_TOKEN], "changed-account")
        self.assertEqual(self.saved, [])

    async def test_config_flow_login_never_renews_itself(self):
        client = PetLibroAPI(self, "UTC", "US", "user", "password")
        self.release.set()
        self.login_response = {"code": 1009}
        with self.assertRaisesRegex(PetLibroAPIError, "1009"):
            await client.login()
        self.assertEqual(self.logins, 1)
        self.login_response = {"code": 0, "data": {"token": "replacement"}}
        self.assertEqual(await client.login(), "replacement")
        self.assertEqual(self.saved, [])
