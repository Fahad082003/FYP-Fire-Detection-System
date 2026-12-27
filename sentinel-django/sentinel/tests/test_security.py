"""Sign-in, roles, CSRF and the live event stream (replaces the SignalR hub tests in ApiIntegrationTests.cs)."""
import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
from unittest import mock

from asgiref.sync import sync_to_async
from django.conf import settings
from django.test import Client
from rest_framework.test import APIClient

from sentinel import events, services
from sentinel.security import hash_password, verify_password

from sentinel.models import AppUser, CameraFeed, SensorNode, SmartSprinkler

from .base import ADMIN_EMAIL, PASSWORD, SENSOR_KEY, SentinelTestCase

# Made by ASP.NET Core Identity itself (PasswordHasher<T>.HashPassword("Passw0rd!"), .NET 8.0.31, 2026-10-26).
DOTNET_HASH = "AQAAAAIAAYagAAAAEG6EF5pmYYGrmPYD28iAQMCdf9PrgvJI1y+hjJL8nVx5vnYi5+lx7DUneURCSm8wiw=="


class PasswordTests(SentinelTestCase):
    def test_hashes_written_by_aspnet_identity_still_verify(self):
        self.assertTrue(verify_password(DOTNET_HASH, "Passw0rd!"))
        self.assertFalse(verify_password(DOTNET_HASH, "passw0rd!"))
        self.assertFalse(verify_password("not base64 at all", "Passw0rd!"))
        self.assertFalse(verify_password("", "Passw0rd!"))

    def test_new_hashes_use_the_identity_v3_format(self):
        stored = hash_password("s3cret-pass")
        self.assertTrue(stored.startswith("AQAAAAIAAYag"))  # v3, PBKDF2-HMAC-SHA512, 100 000 iterations: .NET accepts it
        self.assertTrue(verify_password(stored, "s3cret-pass"))
        self.assertNotEqual(stored, hash_password("s3cret-pass"))  # random salt

    def seed_first_admin(self, configured, console):
        """services.seed() on an empty Users table, with stderr a console or a redirect; returns (logs, stderr)."""
        AppUser.objects.all().delete()
        stderr = io.StringIO()
        stderr.isatty = lambda: console
        with mock.patch.dict(settings.SENTINEL, SEED_ADMIN_PASSWORD=configured), \
                mock.patch("secrets.token_urlsafe", return_value="Fake-Gen3rated-Pw"), mock.patch("sys.stderr", stderr), \
                self.assertLogs("sentinel", "INFO") as logs:
            services.seed()
        return "\n".join(logs.output), stderr.getvalue()

    def test_a_generated_admin_password_is_never_logged(self):
        logs, stderr = self.seed_first_admin("", console=False)  # the supervisor: stderr is logs\django.log
        self.assertFalse(AppUser.objects.exists())  # no admin whose password nobody could safely read
        self.assertIn("Seed__AdminPassword is not set", logs)
        self.assertNotIn("Fake-Gen3rated-Pw", logs + stderr)

        logs, stderr = self.seed_first_admin("", console=True)  # run by hand in a console: shown there once
        self.assertTrue(AppUser.objects.get().check_password("Fake-Gen3rated-Pw"))
        self.assertIn("GENERATED password: Fake-Gen3rated-Pw", stderr)
        self.assertNotIn("Fake-Gen3rated-Pw", logs)

        logs, stderr = self.seed_first_admin("Fake-Configured-Pw", console=False)
        self.assertTrue(AppUser.objects.get().check_password("Fake-Configured-Pw"))
        self.assertNotIn("Fake-Configured-Pw", logs + stderr)

class PageTests(SentinelTestCase):
    def test_pages_need_a_login_and_the_login_page_signs_in(self):
        client = Client(enforce_csrf_checks=True)
        for page in ("/", "/floor-plans", "/ai", "/cameras", "/sensors", "/sprinklers"):
            self.assertRedirects(client.get(page), f"/login?next={page}", fetch_redirect_response=False)
        login = client.get("/login")
        token = login.cookies["csrftoken"].value
        wrong = client.post("/login", {"email": ADMIN_EMAIL, "password": "wrong-pass", "csrfmiddlewaretoken": token})
        self.assertContains(wrong, "Invalid email or password.")
        ok = client.post("/login?next=/floor-plans", {"email": ADMIN_EMAIL, "password": PASSWORD, "csrfmiddlewaretoken": token})
        self.assertRedirects(ok, "/floor-plans", fetch_redirect_response=False)
        # Until live data proves otherwise the banner is never green (audit D-15): the page starts "degraded".
        self.assertContains(client.get("/"), "MONITORING DEGRADED · LIVE LINK DOWN")
        self.admin.refresh_from_db()
        self.assertIsNotNone(self.admin.last_login)  # LastLoginAt is stored, as before

    def test_login_never_redirects_to_another_site(self):
        r = self.client.post("/login?next=https://evil.example/", {"email": ADMIN_EMAIL, "password": PASSWORD})
        self.assertRedirects(r, "/", fetch_redirect_response=False)

    def test_login_page_is_rate_limited_per_client(self):
        for _ in range(10):
            self.client.post("/login", {"email": ADMIN_EMAIL, "password": "wrong-pass"})
        self.assertEqual(self.client.post("/login", {"email": ADMIN_EMAIL, "password": PASSWORD}).status_code, 429)

    def test_api_calls_from_the_browser_session_need_the_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        self.assertEqual(client.post("/api/incidents/dispatch", {"zone": "Ground Floor - Lobby"}, content_type="application/json").status_code, 403)
        client.get("/")  # sets the CSRF cookie, as the dashboard page does
        token = client.cookies["csrftoken"].value
        r = client.post("/api/incidents/dispatch", {"zone": "Ground Floor - Lobby"}, content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(r.status_code, 201)

    def test_only_admins_change_cameras_on_the_cameras_page(self):
        self.client.force_login(self.operator)
        self.assertNotContains(self.client.get("/cameras"), "+ Camera")
        self.assertEqual(self.client.post("/cameras", {"delete": "cam-lobby"}).status_code, 403)
        self.client.force_login(self.admin)
        form = {"id": "cam-gate", "name": "Main Gate", "feed_type": "CCTV", "location_zone": "Ground Floor - Gate",
                "stream_url": "", "stream_format": "Simulated"}
        self.assertContains(self.client.post("/cameras?add", {**form, "location_zone": "Gate"}), "Floor - Area")  # validation shown
        self.assertRedirects(self.client.post("/cameras?add", form), "/cameras", fetch_redirect_response=False)
        self.assertContains(self.client.get("/cameras"), '<td><b>Main Gate</b>', html=False)
        self.assertRedirects(self.client.post("/cameras", {"delete": "cam-gate"}), "/cameras", fetch_redirect_response=False)
        page = self.client.get("/cameras")
        self.assertNotContains(page, '<td><b>Main Gate</b>', html=False)
        self.assertContains(page, "Camera deleted: Main Gate")

    def test_the_easy_form_makes_the_link_and_the_old_settings_address_leads_to_the_cameras(self):
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get("/devices?add"), "/cameras?add", fetch_redirect_response=False)
        form = {"id": "cam-nvr", "name": "NVR 2", "feed_type": "CCTV", "location_zone": "Ground Floor - Gate", "maker": "imou",
                "camera_ip": "10.0.0.5", "camera_password": "p@ss", "camera_channel": "2", "stream_format": "Simulated"}
        self.assertContains(self.client.post("/cameras?add", {**form, "camera_ip": "10.0.0"}), "Enter the IP address")
        self.assertRedirects(self.client.post("/cameras?add", form), "/cameras", fetch_redirect_response=False)
        made = CameraFeed.objects.get(pk="cam-nvr")
        self.assertEqual((made.stream_url, made.stream_format),
                         ("rtsp://admin:p%40ss@10.0.0.5:554/cam/realmonitor?channel=2&subtype=0", "Mjpeg"))
        self.assertNotContains(self.client.get("/cameras?edit=cam-nvr"), "p%40ss")

    def test_a_zone_already_in_use_is_accepted_even_without_the_floor_area_format(self):
        SmartSprinkler.objects.filter(pk="spr-a1").update(zone="Zone A")  # an older database's zone names
        self.client.force_login(self.admin)
        form = {"id": "cam-hall", "name": "Hall", "feed_type": "CCTV", "stream_url": "", "stream_format": "Simulated"}
        self.assertRedirects(self.client.post("/cameras?add", {**form, "location_zone": "Zone A"}), "/cameras", fetch_redirect_response=False)
        self.assertEqual(CameraFeed.objects.get(pk="cam-hall").location_zone, "Zone A")
        self.assertContains(self.client.post("/cameras?add", {**form, "id": "cam-x", "location_zone": "Zone Q"}), "already in use")  # new: needs a dash

    def test_admins_add_and_delete_sensors_and_sprinklers_and_operators_cannot(self):
        self.client.force_login(self.operator)
        page = self.client.get("/sensors?add")
        self.assertNotContains(page, "+ Sensor")
        self.assertEqual(self.client.post("/sensors", {"delete": "smoke-a1"}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/sensors?add"), "Add sensor")
        self.assertContains(self.client.get("/sprinklers?add"), "Add sprinkler")
        sensor = {"id": "smoke-d1", "type": "Smoke", "threshold": "300", "location_zone": "Ground Floor - Lobby"}
        self.assertRedirects(self.client.post("/sensors", sensor), "/sensors", fetch_redirect_response=False)
        made = SensorNode.objects.get(pk="smoke-d1")
        self.assertEqual((made.type, made.threshold, made.location_zone, made.last_reading_at), ("Smoke", 300, "Ground Floor - Lobby", None))
        refused = self.client.post("/sensors", {**sensor, "threshold": "0"})  # a duplicate id and a limit of 0
        self.assertEqual(refused.status_code, 400)
        self.assertContains(refused, "already exists", status_code=400)
        self.assertContains(refused, "Limit must be above 0.", status_code=400)
        sprinkler = {"id": "spr-d1", "zone": "Ground Floor - Lobby", "mode": "Manual"}
        self.assertRedirects(self.client.post("/sprinklers", sprinkler), "/sprinklers", fetch_redirect_response=False)
        self.assertEqual(SmartSprinkler.objects.get(pk="spr-d1").mode, "Manual")
        SmartSprinkler.objects.filter(pk="spr-d1").update(is_active=True)
        self.client.post("/sprinklers", {"delete": "spr-d1"})  # spraying: never removed
        self.assertTrue(SmartSprinkler.objects.filter(pk="spr-d1").exists())
        SmartSprinkler.objects.filter(pk="spr-d1").update(is_active=False)
        for kind, device in (("sprinkler", "spr-d1"), ("sensor", "smoke-d1")):
            self.client.post(f"/{kind}s", {"delete": device})
        self.assertFalse(SmartSprinkler.objects.filter(pk="spr-d1").exists() or SensorNode.objects.filter(pk="smoke-d1").exists())

    def test_logout_needs_a_post(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get("/logout").status_code, 405)
        self.assertRedirects(self.client.post("/logout"), "/login", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/").status_code, 302)


class LiveEventTests(SentinelTestCase):
    async def read_event(self, stream) -> tuple[str, dict]:
        while True:
            chunk = (await asyncio.wait_for(anext(stream), 5)).decode()
            if chunk.startswith("event: "):
                name, data = chunk.split("\n")[:2]
                return name[7:], json.loads(data[6:])

    async def test_stream_sends_the_snapshot_then_every_device_frame(self):
        self.assertEqual((await self.async_client.get("/api/events")).status_code, 401)
        await self.async_client.aforce_login(self.operator)
        response = await self.async_client.get("/api/events")
        self.assertEqual(response["Content-Type"], "text/event-stream")
        stream = aiter(response.streaming_content)
        name, snapshot = await self.read_event(stream)
        self.assertEqual((name, len(snapshot["cameras"])), ("snapshot", 4))

        r = await sync_to_async(self.post_frame)(cameraId="cam-lobby", normalized=True,
                                                 detections=[{"category": "Human", "bbox": [0.1, 0.1, 0.2, 0.4], "trackId": "p1"}])
        self.assertEqual(r.status_code, 202)
        name, frame = await self.read_event(stream)
        self.assertEqual((name, frame["cameraId"], frame["humanCount"]), ("detection", "cam-lobby", 1))
        # A closed browser tab: the server cancels the read that is waiting for the next event (as Django's ASGI handler does).
        pending = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0.05)
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pending
        self.assertEqual(events.subscriber_count(), 0)  # a closed dashboard is forgotten

    def test_device_keys_cannot_open_the_dashboard_stream(self):
        self.assertEqual(APIClient(HTTP_X_DEVICE_KEY="test-device-key").get("/api/events").status_code, 401)


class DeviceRoleTests(SentinelTestCase):
    """Least privilege: the AI service's key and a sensor gateway's key each reach only their own endpoints; no device key
    switches a relay or acts as an operator. Wrong role: 403. Operator-only endpoint, wrong or missing key: 401."""
    QUIET = {"cameraId": "cam-lobby", "frameWidth": 640, "frameHeight": 480, "detections": []}
    READING = {"value": 21.0}
    TELEMETRY = {"readings": [{"sensorId": "temp-b1", "value": 22.0}]}
    # (method, path, body, AI service, sensor gateway)
    MATRIX = [
        ("get", "/api/cameras", None, 200, 403),  # the camera list holds the stream credentials
        ("get", "/api/cameras/cam-lobby", None, 200, 403),
        ("post", "/api/detections", QUIET, 202, 403),
        ("get", "/api/iot/sensors", None, 403, 200),
        ("get", "/api/iot/sensors/temp-a1", None, 403, 200),
        ("post", "/api/iot/sensors/temp-a1/readings", READING, 403, 200),
        ("post", "/api/iot/telemetry", TELEMETRY, 403, 200),
        ("get", "/api/iot/sprinklers", None, 403, 200),  # read-only relay state (the simulator puts its fire out with it)
        ("get", "/api/iot/sensors/temp-a1/history", None, 401, 401),
        ("post", "/api/iot/sprinklers/spr-a1/toggle", {"isActive": True}, 401, 401),
        ("post", "/api/iot/sprinklers/master", {"isActive": True}, 401, 401),
        ("get", "/api/incidents", None, 401, 401),
        ("post", "/api/incidents/dispatch", {"zone": "Ground Floor - Lobby"}, 401, 401),
        ("put", "/api/cameras/cam-lobby/calibration", {}, 401, 401),
    ]

    def call(self, client, method, path, body):
        return getattr(client, method)(path, body, format="json") if body is not None else getattr(client, method)(path)

    def test_each_device_key_reaches_only_its_own_endpoints(self):
        clients = {"AI service": (self.device, 3), "sensor gateway": (self.sensor, 4),
                   "wrong key": (APIClient(HTTP_X_DEVICE_KEY="not-a-key"), None), "no key": (APIClient(), None)}
        for row in self.MATRIX:
            method, path, body = row[:3]
            for name, (client, column) in clients.items():
                with self.subTest(path=path, method=method, caller=name):
                    self.assertEqual(self.call(client, method, path, body).status_code, row[column] if column else 401)
        self.assertEqual(SmartSprinkler.objects.filter(is_active=True).count(), 0)  # no device call switched a relay

    def test_operators_keep_their_access(self):
        self.assertEqual(self.op.post("/api/iot/sensors/temp-a1/readings", self.READING, format="json").status_code, 200)
        self.assertEqual(self.op.get("/api/iot/sensors/temp-a1/history").status_code, 200)
        self.assertEqual(self.op.get("/api/cameras").status_code, 200)
        self.assertTrue(self.op.post("/api/iot/sprinklers/spr-a1/toggle", {"isActive": True}, format="json").json()["isActive"])
        self.assertEqual(self.op.post("/api/iot/sprinklers/master", {"isActive": False}, format="json").status_code, 200)

    def test_a_role_without_a_configured_key_is_disabled_and_never_falls_back_to_the_other_key(self):
        with mock.patch.dict(settings.SENTINEL, SENSOR_API_KEY=""):
            self.assertEqual(self.sensor.post("/api/iot/telemetry", self.TELEMETRY, format="json").status_code, 401)
            self.assertEqual(self.device.post("/api/iot/telemetry", self.TELEMETRY, format="json").status_code, 403)
            self.assertEqual(self.device.post("/api/detections", self.QUIET, format="json").status_code, 202)  # AI unaffected
        with mock.patch.dict(settings.SENTINEL, DEVICE_API_KEY=""):
            self.assertEqual(self.device.post("/api/detections", self.QUIET, format="json").status_code, 401)
            self.assertEqual(self.sensor.post("/api/detections", self.QUIET, format="json").status_code, 403)
            self.assertEqual(self.sensor.post("/api/iot/telemetry", self.TELEMETRY, format="json").status_code, 200)

    def test_the_same_key_for_both_roles_stops_the_server_without_printing_it(self):
        key = "one-key-for-everything-0123456789"
        env = {**os.environ, "SENTINEL_NO_DOTENV": "1", "Jwt__SigningKey": "test-only-signing-key-0123456789abcdef",
               "Device__ApiKey": key, "Device__SensorApiKey": key}
        r = subprocess.run([sys.executable, "-c", "import config.settings"], cwd=settings.BASE_DIR, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must be different keys", r.stderr)
        self.assertNotIn(key, r.stderr + r.stdout)
        self.assertNotEqual(settings.SENTINEL["DEVICE_API_KEY"], SENSOR_KEY)  # and the test keys themselves differ
