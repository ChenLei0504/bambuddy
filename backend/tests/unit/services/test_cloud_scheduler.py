"""Exercise the real native scheduler and SQLite claim. No physical devices."""

from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services import print_scheduler as module
from backend.app.services.open_bamboo.client import CloudPrinterClient
from backend.app.services.open_bamboo.dispatch import queue_key
from backend.tests.unit.test_scheduler_busy_reasons_3018 import _scheduler, one_printer  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["accepted", "timeout", "rejected", "cancel", "swap", "last", "manual", "callback", "empty_code", "future", "different", "off", "invalid", "disabled", "device", "blocked"])
async def test_cloud_dispatch(one_printer, case):  # noqa: F811
    farm = one_printer
    item_id = await farm.add_item()
    changer = case not in ("accepted", "timeout", "rejected", "cancel")
    swaps = case in ("swap", "callback", "device")
    if swaps or case in ("manual", "future", "different", "off"):
        next_id = await farm.add_item(position=1)
    with ZipFile(farm.base_dir / "archives/job-0.3mf", "w") as z:
        z.writestr("Metadata/plate_11.gcode", "; dry run\n; EXECUTABLE_BLOCK_END")
        z.writestr("Metadata/plate_11.gcode.md5", "old")
        z.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="11"/>'
            '<filament id="9" type="PETG" color="#EBE6E6" used_g="1"/></plate></config>',
        )
    async with farm.session_maker() as db:
        printer = await db.get(Printer, farm.printer_id)
        printer.ip_address = "cloud.invalid"
        printer.model = "A1"
        item = await db.get(PrintQueueItem, item_id)
        item.ams_mapping = "[-1,-1,-1,-1,-1,-1,-1,-1,254]"
        item.plate_id = 11
        if changer:
            from backend.app.models.settings import Settings
            import json

            printer.plate_capacity = printer.plates_remaining = 3
            item.gcode_injection = True
            if case == "manual":
                (await db.get(PrintQueueItem, next_id)).manual_start = True
            if case == "different":
                (await db.get(PrintQueueItem, next_id)).printer_id = None
            if case == "future":
                from datetime import datetime, timezone, timedelta
                (await db.get(PrintQueueItem, next_id)).scheduled_time = datetime.now(timezone.utc) + timedelta(days=1)
            if case == "off":
                item.auto_off_after = True
            if case == "invalid":
                item.clears_plate = True
            db.add(Settings(key="require_plate_clear", value="false" if case == "disabled" else "true"))
            code = "" if case == "empty_code" else "M400 ; mock change"
            entries = {"A1": {"end_gcode": code}}
            if case in ("device", "blocked"):
                entries["A1"]["end_gcode"] = "M400 ; wrong machine"
                entries["@device:SERIAL"] = {
                    "mode": "disabled" if case == "blocked" else "custom", "model": "A1", "end_gcode": code,
                }
            db.add(Settings(key="gcode_snippets", value=json.dumps(entries)))
        item.use_ams = False
        item.filament_overrides = "[]"
        await db.commit()
        key = queue_key(item)

    client = CloudPrinterClient("SERIAL", "A1")
    client.queue_printer_id = farm.printer_id
    channel = client.print_channel = AsyncMock()
    channel.closed = False
    channel.reconcile.return_value = None
    channel.call.return_value = {"state": "accepted", "dispatch": "not_sent"}
    if case == "timeout":
        channel.call.side_effect = TimeoutError()
    if case == "rejected":
        channel.call.return_value = {"state": "failed", "dispatch": "not_sent"}
    client.ingest(
        {
            "device_id": "SERIAL",
            "frame": "1",
            "generation": "g1",
            "online": True,
            "age_ms": 0,
            "print": {"command": "push_status", "gcode_state": "FINISH"},
        }
    )
    client.state.raw_data["vt_tray"] = [{"id": "254", "tray_type": "PETG", "tray_color": "FFFFFFFF"}]

    async def read():
        async with farm.session_maker() as db:
            return await db.get(PrintQueueItem, item_id)

    original = client.prepare_plate

    async def prepare(*args, **kwargs):
        prepared = await original(*args, **kwargs)
        if case == "cancel":
            async with farm.session_maker() as db:
                (await db.get(PrintQueueItem, item_id)).status = "cancelled"
                await db.commit()
        return prepared

    with (
        patch.dict(module.printer_manager._clients, {farm.printer_id: client}),
        patch.object(client, "prepare_plate", prepare),
    ):
        async with _scheduler(farm, idle=True) as scheduler:
            if changer:
                scheduler._plate_changer_ids.add(farm.printer_id)
            await scheduler._dispatch_one(item_id, farm.printer_id)
            module.upload_file_async.assert_not_awaited()
            module.delete_file_async.assert_not_awaited()
            module.printer_manager.start_print.assert_not_called()
            scheduler._watchdog_print_start.assert_not_awaited()
            row = await read()
            if case in ("empty_code", "invalid", "disabled", "blocked"):
                assert row.status == "failed"
                channel.call.assert_not_awaited()
                return
            if changer:
                from pathlib import Path
                import hashlib

                file = channel.call.call_args.args[0]["command"]["payload"]["file"]
                source = farm.base_dir / "archives/job-0.3mf"
                assert row.cloud_plate_action == ("swap" if swaps else "retain")
                from backend.app.services.open_bamboo.plates import cleanup
                async with farm.session_maker() as db:
                    await cleanup(db)
                assert Path(file["path"]).exists()
                assert file["sha256"] == hashlib.sha256(Path(file["path"]).read_bytes()).hexdigest()
                with ZipFile(source) as archive:
                    assert b"mock change" not in archive.read("Metadata/plate_11.gcode")
                with ZipFile(file["path"]) as archive:
                    body = archive.read("Metadata/plate_11.gcode")
                    assert b"wrong machine" not in body
                    assert (b"mock change" in body) == swaps
                    if swaps:
                        assert body.index(b"mock change") < body.index(b"EXECUTABLE_BLOCK_END")
                        assert archive.read("Metadata/plate_11.gcode.md5") == hashlib.md5(body).hexdigest().upper().encode()
            if case == "cancel":
                assert row.status == "cancelled"
                channel.call.assert_not_awaited()
                return
            channel.call.assert_awaited_once()
            assert channel.call.call_args.args[0]["key"] == key
            if case == "rejected":
                assert row.status == "failed"
                return
            from backend.app.main import _completion_belongs_to_queue_item

            assert not await _completion_belongs_to_queue_item(None, row, {})
            assert not await _completion_belongs_to_queue_item(None, row, {"subtask_name": "other"})
            assert not await _completion_belongs_to_queue_item(None, row, {"subtask_name": "bb-" + key[:32]})
            assert row.started_at is None
            assert row.waiting_reason == ("cloud_review" if case == "timeout" else "cloud_wait")
            if case == "accepted":
                import asyncio

                async def stall(_item, _serial):
                    await asyncio.Event().wait()

                channel.reconcile.side_effect = stall
                with patch("backend.app.services.open_bamboo.dispatch.RECONCILE_TIMEOUT", 0.02):
                    await asyncio.wait_for(scheduler._close_stranded_printing_items(), 2)
                assert (await read()).waiting_reason == "cloud_review"
                channel.reconcile.side_effect = None
            await scheduler._close_stranded_printing_items()
            assert (await read()).status == "printing"
            channel.reconcile.return_value = "completed"
            await scheduler._close_stranded_printing_items()
            row = await read()
            assert row.status == "printing" and row.started_at is None and row.waiting_reason == "cloud_review"
            channel.reconcile.return_value = None
            client.state.state = "RUNNING"
            client.state.subtask_name = "external"
            await scheduler._close_stranded_printing_items()
            assert (await read()).started_at is None
            client.state.subtask_name = "bb-" + key[:32]
            await scheduler._close_stranded_printing_items()
            assert (await read()).started_at is not None
            assert await _completion_belongs_to_queue_item(None, await read(), {"subtask_name": "bb-" + key[:32]})
            if case == "callback":
                from backend.app.services.open_bamboo.plates import on_finish

                async with farm.session_maker() as db:
                    assert not await on_finish(db, farm.printer_id, "bb-other")
                    assert await on_finish(db, farm.printer_id, "bb-" + key[:32])
                    assert await on_finish(db, farm.printer_id, "bb-" + key[:32])
            client.state.state = "FINISH"
            channel.reconcile.return_value = "completed"
            await scheduler._close_stranded_printing_items()
            assert (await read()).status == "completed"
            module.printer_manager.set_awaiting_plate_clear.assert_called_with(farm.printer_id, not swaps)
            if changer:
                async with farm.session_maker() as db:
                    assert (await db.get(Printer, farm.printer_id)).plates_remaining == (2 if swaps else 3)
                    await cleanup(db)
                    if swaps:
                        assert not Path(file["path"]).exists()
                    assert source.exists()
            channel.call.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_named_printer_receives_channel(tmp_path):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from backend.app.services.open_bamboo.runtime import cloud_inventory
    from backend.app.services.printer_manager import PrinterManager

    @asynccontextmanager
    async def stream(binary, mode, directory, channels):
        assert mode == "--queue"
        channels.append(SimpleNamespace(closed=False))

        async def rows():
            yield {"devices": [{"device_id": "P1"}, {"device_id": "P2"}]}
            await asyncio.Event().wait()

        yield rows()

    async def register(inventory):
        return {
            sn: Printer(id=idx, name=sn, serial_number=sn, model="A1", ip_address="cloud.invalid")
            for idx, sn in enumerate(["P1", "P2"], 1)
        }

    manager = PrinterManager()
    with (
        patch("backend.app.services.open_bamboo.runtime.status_stream", stream),
        patch("pathlib.Path.is_symlink", return_value=True),
    ):
        async with cloud_inventory(manager, "fake", tmp_path, register=register, queue_serial="P2"):
            assert not manager.supports_dispatch(1)
            assert manager.supports_dispatch(2)
            assert manager.get_client(1).print_channel is None
        async with cloud_inventory(manager, "fake", tmp_path, register=register, queue_serial="P1,P2"):
            assert manager.supports_dispatch(1) and manager.supports_dispatch(2)
            assert manager.get_client(1).queue_printer_id == 1
            assert manager.get_client(2).queue_printer_id == 2
            assert manager.get_client(1).print_channel is manager.get_client(2).print_channel
    assert not manager.get_all_statuses()


@pytest.mark.parametrize("value", ["*", "P1,", "P1,,P2", "P1, P2", "P1;P2"])
def test_reject_invalid_cloud_targets(value):
    from backend.app.services.open_bamboo.runtime import queue_targets

    with pytest.raises(ValueError):
        queue_targets(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,state", [("pause","RUNNING"), ("resume","PAUSE"), ("stop","RUNNING"), ("light","FINISH")])
async def test_card_control(action, state):
    import time
    from backend.app.api.printer_control import control
    from fastapi import HTTPException

    client = CloudPrinterClient("SERIAL", "A1")
    client.queue_printer_id = 4
    channel = client.print_channel = AsyncMock()
    channel.closed = False
    channel.call.return_value = {"state": "succeeded", "dispatch": "confirmed"}
    client.state.state = state
    client.state.connected = True
    client._expires = time.monotonic() + 30
    client.state.subtask_name = "bb-" + "a" * 32
    opts = {"on": True} if action == "light" else {}
    assert await control(client, 4, action, **opts)
    req = channel.call.call_args.args[0]
    assert req["action"] == action and req["device_id"] == "SERIAL"
    assert req["op"] == "card.control"
    assert req["on"] if action == "light" else req["tag"] == client.state.subtask_name
    with pytest.raises(HTTPException):
        await control(client, 5, action, **opts)
    client.state.subtask_name = "other"
    with pytest.raises(HTTPException):
        await control(client, 4, action)
    channel.call.assert_awaited_once()


def test_cloud_wake_on_state_change_only():
    client = CloudPrinterClient("SERIAL", "A1")
    client.queue_printer_id = 4
    with patch.object(module.scheduler, "notify_cloud_state_change") as wake:
        for i, state in enumerate(["RUNNING", "RUNNING", "FINISH", "FINISH"], 1):
            assert client.ingest({"device_id":"SERIAL", "frame":str(i), "generation":"g1", "age_ms":0,
                                  "online":True, "print":{"command":"push_status","gcode_state":state,
                                  "subtask_name":"bb-" + "b"*32, "lights_report":[{"node":"chamber_light","mode":"on"}]}})
        assert client.state.chamber_light
        assert wake.call_count == 2

@pytest.mark.asyncio
async def test_thermal_and_motion_routes():
    import time
    from fastapi import HTTPException
    from backend.app.api.routes import printers as routes

    client = CloudPrinterClient("SERIAL", "A1")
    client.queue_printer_id = 4
    client.print_channel = channel = AsyncMock()
    channel.closed = False
    channel.call.return_value = {"state": "succeeded", "dispatch": "confirmed"}
    client.state.connected = True
    client.state.state = "FINISH"
    client._expires = time.monotonic() + 30
    db = AsyncMock()
    db.execute.return_value = one = Mock()
    one.scalar_one_or_none.return_value = True
    with patch.object(routes.printer_manager, "get_client", return_value=client):
        for fn, args, action in [(routes.set_nozzle_temperature, (210, 0), "nozzle"),
                                 (routes.set_bed_temperature, (0,), "bed"),
                                 (routes.xy_jog, (0, -10), "jog"), (routes.bed_jog, (1,), "jog"),
                                 (routes.home_axes, ("all",), "home")]:
            assert (await fn(4, *args, db=db))["success"]
            assert channel.call.call_args.args[0]["action"] == action
        client.state.state = "RUNNING"
        with pytest.raises(HTTPException):
            await routes.xy_jog(4, 1, 0, db=db)
        assert channel.call.await_count == 5
        from backend.app.services.open_bamboo.dispatch import Rejected
        for error in ("no_device_ack", "device_error_84033545"):
            channel.call.side_effect = Rejected(error)
            with pytest.raises(HTTPException) as exc:
                await routes.set_bed_temperature(4, 55, db=db)
            assert exc.value.status_code == 409
            if error.startswith("device_error_"):
                assert "84033545" in exc.value.detail
        assert channel.call.await_count == 7


def test_per_printer_snippets():
    import json
    from types import SimpleNamespace
    from backend.app.schemas.settings import AppSettingsUpdate
    from backend.app.services.gcode_snippets import resolve, DeviceSnippetError

    first = SimpleNamespace(serial_number="ONE", model="A1")
    second = SimpleNamespace(serial_number="TWO", model="A1")
    snippets = {"A1": {"end_gcode": "default"}, "@device:ONE": {"model": "A1", "mode": "custom", "end_gcode": "one"}}
    AppSettingsUpdate(gcode_snippets=json.dumps(snippets))
    assert resolve(snippets, first)["end_gcode"] == "one"
    assert resolve(snippets, second)["end_gcode"] == "default"
    for invalid in ({"mode": "disabled"}, {"model": "P1S"}, {"end_gcode": ""}, {"mode": "bad"}):
        with pytest.raises(DeviceSnippetError):
            resolve({**snippets, "@device:ONE": {**snippets["@device:ONE"], **invalid}}, first)
    with pytest.raises(ValueError):
        AppSettingsUpdate(gcode_snippets=json.dumps({"@device:ONE": {"mode": "bad"}}))
