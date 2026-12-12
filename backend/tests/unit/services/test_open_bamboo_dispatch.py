import asyncio
import json
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest

from backend.app.services.bambu_mqtt import PrinterState
from backend.app.services.open_bamboo.dispatch import PrintChannel, prepare
from backend.app.services.print_scheduler import PrintScheduler

SERIAL = "01P00C490800270"


@pytest.fixture
def plate(tmp_path):
    path = tmp_path / "sample.gcode.3mf"
    with ZipFile(path, "w") as z:
        z.writestr("Metadata/plate_11.gcode", "; offline")
        z.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="11"/>'
            '<filament id="9" type="PETG" color="#EBE6E6" used_g="1"/></plate></config>',
        )
    item = SimpleNamespace(id=35, created_at=datetime(2026, 12, 1), bed_levelling=True, flow_cali=False)
    state = PrinterState()
    state.raw_data = {
        "ams": [{"id": "0", "tray": [{"id": "3", "tray_type": "PETG", "tray_color": "FFFFFFFF"}]}],
        "vt_tray": [{"id": "254", "tray_type": "PETG", "tray_color": "FF0000FF"}],
    }
    loaded = PrintScheduler()._build_loaded_filaments(state)

    def make(slot):
        return prepare(item, SERIAL, path, 11, [-1] * 8 + [slot], loaded, timelapse=False)

    return make


@pytest.mark.parametrize(("slot", "mode", "location"), [(254, "external", "external"), (3, "ams", "ams-0-slot-3")])
def test_sparse_plate(plate, slot, mode, location):
    request = plate(slot)
    payload = request["command"]["payload"]
    assert payload["file"]["plate_index"] == 11
    assert payload["supply"] == mode
    assert payload["materials"][0]["source_filament_id"] == "8"
    assert payload["materials"][0]["slot_id"] == location
    assert request == plate(slot)
    assert plate(3)["key"] == plate(254)["key"]
    if folder := os.getenv("BB_OFFLINE_FIXTURES"):
        from pathlib import Path

        (Path(folder) / (mode + ".json")).write_text(json.dumps(request), encoding="utf8")


@pytest.mark.parametrize("slot", [-1, None, True, 1, 255])
def test_unresolved(plate, slot):
    with pytest.raises(ValueError):
        plate(slot)


@pytest.mark.asyncio
async def test_no_resubmit_on_disconnect(plate):
    writer = Mock(drain=AsyncMock())
    channel = PrintChannel(writer)
    task = asyncio.create_task(channel.call(plate(3)))
    await asyncio.sleep(0)
    channel.close()
    with pytest.raises(ConnectionError):
        await task
    writer.write.assert_called_once()
    assert not channel.pending


@pytest.mark.asyncio
async def test_receipt_only(plate):
    request = plate(254)
    writer = Mock(drain=AsyncMock())
    channel = PrintChannel(writer)
    task = asyncio.create_task(channel.lookup(request))
    await asyncio.sleep(0)
    msg = json.loads(writer.write.call_args.args[0])
    assert msg["op"] == "command.get" and "command" not in msg
    assert not channel.receive({"print": {}})
    receipt = {
        "kind": "print",
        "command_id": "c",
        "device_id": SERIAL,
        "idempotency_key": request["key"],
        "state": "accepted",
        "dispatch": "not_sent",
    }
    assert channel.receive({"reply": msg["request_id"], "receipt": receipt})
    assert (await task)["dispatch"] == "not_sent"


@pytest.mark.asyncio
async def test_claim_and_native_state_required(plate):
    from backend.app.services.open_bamboo.client import CloudPrinterClient

    client = CloudPrinterClient(SERIAL, "P1S")
    assert client.ingest(
        {
            "device_id": SERIAL,
            "frame": "1",
            "generation": "g1",
            "online": True,
            "age_ms": 0,
            "print": {"command": "push_status", "gcode_state": "IDLE"},
        }
    )
    client.state.raw_data["vt_tray"] = [{"id": "254", "tray_type": "PETG", "tray_color": "FF0000FF"}]
    client.queue_printer_id = 2
    client.print_channel = AsyncMock()
    client.print_channel.call.return_value = {"state": "accepted", "dispatch": "not_sent"}
    item = SimpleNamespace(
        id=35, printer_id=1, status="printing", created_at=datetime(2026, 12, 1), bed_levelling=True, flow_cali=False
    )
    path = plate(254)["command"]["payload"]["file"]["path"]

    async def send():
        return await client.submit_plate(PrintScheduler(), item, path, 11, [-1] * 8 + [254], timelapse=False)

    with pytest.raises(ValueError):
        await send()
    item.printer_id = 2
    assert (await send())["dispatch"] == "not_sent"
    assert client.state.state == "IDLE"
    client.state.state = "RUNNING"
    with pytest.raises(ConnectionError):
        await send()
    client.print_channel.call.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    [
        {"correlation": "unverified"},
        {"quiescent": False},
        {"source": "unknown"},
        {"error_code": None},
        {"error_code": False},
        {"error_code": "0"},
        {"error_code": 1},
        {"state": "cancelled"},
        {},
    ],
)
def test_terminal_requires_printer_evidence(change):
    from backend.app.services.open_bamboo.dispatch import confirmed_outcome

    terminal = {
        "state": "completed",
        "source": "printer_report",
        "correlation": "matched",
        "quiescent": True,
        "error_code": 0,
        **change,
    }
    job = {"device_id": SERIAL, "job_id": "j1", "state": "completed", "terminal": terminal}
    receipt = {"device_id": SERIAL, "job_id": "j1", "state": "succeeded", "dispatch": "confirmed", "job": job}
    assert confirmed_outcome(receipt) == (None if change else "completed")
    assert confirmed_outcome({**receipt, "job_id": "j2"}) is None
    assert confirmed_outcome({**receipt, "state": "working", "dispatch": "may_have_been_sent"}) is None
    assert confirmed_outcome({**receipt, "job": {"state": "printing"}}) is None
    assert confirmed_outcome({"state": "failed", "dispatch": "may_have_been_sent"}) is None
    assert confirmed_outcome({"state": "failed", "dispatch": "not_sent"}) == "failed"


@pytest.mark.asyncio
async def test_closed_channel_never_writes(plate):
    writer = Mock(drain=AsyncMock())
    channel = PrintChannel(writer)
    channel.close()
    with pytest.raises(ConnectionError):
        await channel.call(plate(254))
    writer.write.assert_not_called()


def test_queue_signing_config(tmp_path):
    from backend.app.services.open_bamboo.runtime import queue_signing_config

    for part in ("cert", "crl", "key"):
        with pytest.raises(ValueError):
            queue_signing_config(tmp_path)
        (tmp_path / f"slicer_{part}.pem").write_text("fixture")
    settings = queue_signing_config(tmp_path)
    assert len(settings) == 3
    assert f"slicer_key_pem = {tmp_path / 'slicer_key.pem'}" in settings
    assert all("fixture" not in line for line in settings)
