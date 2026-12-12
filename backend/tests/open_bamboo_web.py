"""End-to-end native sign-in, inventory, card and logout with a simulated cloud."""

import asyncio
import os
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx


async def login(self, account, password):
    assert account == "13800000000" and password == "dummy"
    self.access_token = "unit-test-only"
    return {"success": True}


@asynccontextmanager
async def stream(*args):
    async def rows():
        yield {"devices": [{"device_id": "FAKE001", "name": "Test A1", "model": "Bambu Lab A1"}]}
        yield {
            "device_id": "FAKE001",
            "frame": "1",
            "generation": "g1",
            "online": True,
            "age_ms": 0,
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "layer_num": 17,
                "total_layer_num": 39,
                "mc_percent": 42,
                "nozzle_temper": 220,
                "bed_temper": 60,
            },
        }
        await asyncio.Event().wait()

    yield rows()


async def main():
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client,
    ):
        path = "/api/v1/printers/"
        assert (await client.post("/api/v1/auth/setup", json={"auth_enabled": True})).status_code == 403
        assert (await client.post("/api/v1/auth/setup", json={"auth_enabled": False})).status_code == 200
        assert (await client.request("GET", "/api/v1/auth/status")).json() == {
            "auth_enabled": False, "requires_setup": False,
        }
        assert (await client.post("/api/v1/auth/ws-token")).json()["token"]
        assert (await client.post("/api/v1/auth/disable")).status_code == 403
        assert (await client.request("GET", path)).json() == []
        reply = await client.post(
            "/api/v1/cloud/login", json={"region": "china", "email": "13800000000", "password": "dummy"}
        )
        assert reply.status_code == 200 and reply.json()["success"], reply.status_code
        for _ in range(40):
            await asyncio.sleep(0.05)
            items = (await client.request("GET", path)).json()
            if items:
                break
        assert len(items) == 1 and items[0]["model"] == "A1"
        status = (await client.request("GET", path + str(items[0]["id"]) + "/status")).json()
        assert status["connected"] and status["layer_num"] == 17 and status["state"] == "RUNNING"
        assert (await client.post(path, json={})).status_code == 403
        assert (await client.post("/api/v1/cloud/logout")).status_code == 200
        await asyncio.sleep(0.2)
        assert (await client.request("GET", path)).json() == []
        print("PASS web login, import, native status, read-only guard, logout")


if __name__ == "__main__":
    temp = TemporaryDirectory()
    os.environ.update(DATA_DIR=temp.name, LOG_DIR=temp.name, LOG_TO_FILE="false", BAMBUDDY_CLOUD_PREVIEW_AUTH="web")
    from backend.app.main import app
    from backend.app.services.bambu_cloud import BambuCloudService

    with (
        patch.object(BambuCloudService, "login_request", login),
        patch("backend.app.services.open_bamboo.runtime.status_stream", stream),
        patch("backend.app.services.open_bamboo.preview.httpx.AsyncClient.get") as profile,
    ):
        from unittest.mock import Mock

        profile.return_value = Mock()
        profile.return_value.json.return_value = {"uidStr": "123"}
        try:
            asyncio.run(main())
        finally:
            import logging

            logging.shutdown()
            temp.cleanup()
