import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from backend.app.models.printer import Printer
from backend.app.services.open_bamboo.runtime import registered_preview
from backend.app.services.printer_manager import PrinterManager


@pytest.mark.parametrize("matching", [True, False])
def test_preview_scope(tmp_path, matching):
    source = tmp_path / "auth"
    source.write_text(
        json.dumps(
            {
                "region": "CN",
                "user_id": "1",
                "access_token": "mock",
                "expires_at": "placeholder",
                "refresh_token": "unused",
            }
        )
    )
    initial = source.read_bytes()
    db = AsyncMock()
    result = Mock()
    db.execute.return_value = result
    result.scalars.return_value.all.return_value = [
        Printer(id=9, serial_number="A" if matching else "Z", name="test", model="A1")
    ]
    manager = PrinterManager()
    paths = []

    @asynccontextmanager
    async def stream(binary, mode, directory):
        assert mode == "--discover"
        path = Path(directory)
        paths.append(path)
        assert "refresh_token" not in json.loads((path / "obn.auth.json").read_text())
        assert "block_cloud = 0" in (path / "obn.conf").read_text()

        async def rows():
            yield {"devices": [{"device_id": "A"}, {"device_id": "B"}]}
            yield {
                "device_id": "A",
                "frame": "1",
                "generation": "g1",
                "online": True,
                "age_ms": 0,
                "print": {"command": "push_status", "gcode_state": "PAUSE"},
            }
            await asyncio.Event().wait()

        yield rows()

    async def run():
        async with registered_preview(manager, db, source) as printers:
            await asyncio.sleep(0)
            assert list(printers) == [9]
            assert manager.get_status(9).state == "PAUSE"
            assert manager.get_client(9).state is manager.get_status(9)
            assert manager.get_client(9).supports_dispatch is False

    with patch("backend.app.services.open_bamboo.runtime.status_stream", stream):
        if matching:
            asyncio.run(run())
        else:
            with pytest.raises(ValueError, match="No active"):
                asyncio.run(run())
    assert not manager.get_all_statuses()
    assert source.read_bytes() == initial
    assert paths and not paths[0].exists()


@pytest.mark.asyncio
async def test_mixed_inventory_preserves_lan_and_cloud_identity(db_session, printer_1):
    from backend.app.services.open_bamboo.preview import import_inventory

    inventory = [{"device_id": printer_1.serial_number, "name": "cloud alias"}, {"device_id": "A2"}]
    first = await import_inventory(db_session, "1", inventory, mixed=True)
    assert list(first) == ["A2"]
    cloud_id = first["A2"].id
    assert cloud_id != printer_1.id
    second = await import_inventory(db_session, "1", inventory, mixed=True)
    assert second["A2"].id == cloud_id
    second["A2"].is_active = False
    await db_session.commit()
    assert not await import_inventory(db_session, "1", inventory, mixed=True)
    await db_session.refresh(printer_1)
    assert printer_1.is_active and printer_1.name == "Printer 1"
    assert printer_1.ip_address == "192.168.1.250"
    with pytest.raises(ValueError, match="dedicated"):
        await import_inventory(db_session, "2", inventory, mixed=True)
