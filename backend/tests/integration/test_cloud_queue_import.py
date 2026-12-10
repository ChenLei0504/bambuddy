"""Use the production printer registry and queue with a fake Bambu inventory."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from backend.app.models.printer import Printer
from backend.app.services.bambu_cloud import BAMBU_API_BASE_CN
from backend.app.services.printer_manager import printer_manager

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
IMPORT = "/api/v1/cloud/devices/TEST123/import"


@pytest.fixture
def inventory():
    cloud = AsyncMock()
    cloud.base_url = BAMBU_API_BASE_CN
    cloud.is_authenticated = True
    cloud.get_devices.return_value = {
        "devices": [{"dev_id": "TEST123", "name": "Workshop", "dev_model_name": "N2S", "access_code": "private"}]
    }
    with patch("backend.app.api.routes.cloud.build_authenticated_cloud", return_value=cloud):
        yield cloud


async def test_cloud_target_stages_in_existing_queue(async_client, db_session, inventory, archive_factory):
    with patch.object(printer_manager, "test_connection") as lan:
        response = await async_client.post(IMPORT)
        lan.assert_not_called()
    assert response.status_code == 201, response.text
    device = response.json()
    assert device["is_cloud"] and not device["is_active"] and device["model"] == "A1"
    assert "private" not in response.text
    printer = await db_session.get(Printer, device["id"])
    assert printer.access_code == ""
    assert not await printer_manager.connect_printer(printer)
    assert (await async_client.post(IMPORT)).status_code == 409
    assert (await async_client.patch(f"/api/v1/printers/{printer.id}", json={"is_active": True})).status_code == 409
    archive = await archive_factory(printer.id, with_run=False)
    queued = await async_client.post("/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id})
    assert queued.status_code in (200, 201), queued.text
    item = queued.json()
    assert item["manual_start"] and item["status"] == "pending"
    assert (await async_client.post(f"/api/v1/queue/{item['id']}/start")).status_code == 409


async def test_unbound_serial_cannot_be_imported(async_client, db_session, inventory):
    inventory.get_devices.return_value = {"devices": []}
    assert (await async_client.post(IMPORT)).status_code == 404
    assert not await db_session.scalar(select(Printer.id).where(Printer.serial_number == "TEST123"))


async def test_keep_existing_lan_printer(async_client, db_session, inventory, printer_factory):
    lan = await printer_factory(serial_number="TEST123")
    original = (lan.ip_address, lan.access_code, lan.name)
    assert (await async_client.post(IMPORT)).status_code == 409
    await db_session.refresh(lan)
    assert not lan.is_cloud
    assert (lan.ip_address, lan.access_code, lan.name) == original
