import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from backend.app.api.printer_control import control, stop_cloud_print
from backend.app.api.routes import printers
from backend.app.services.open_bamboo.client import CloudPrinterClient
from backend.app.services.open_bamboo.dispatch import queue_key


@pytest.fixture
def client():
    c = CloudPrinterClient("SERIAL", "P1S")
    c.queue_printer_id = 4
    c.print_channel = AsyncMock()
    c.print_channel.closed = False
    c.print_channel.call.return_value = {"state":"succeeded", "dispatch":"confirmed"}
    c.state.state = "FINISH"
    c.state.connected = True
    c._expires = time.monotonic() + 30
    c.state.raw_data["ams"] = [{"id":"0","tray":[{"id":"3","exists":True}]}]
    return c


@pytest.mark.asyncio
@pytest.mark.parametrize("action,params,expected", [
    ("speed", {"value":3}, {"value":3}),
    ("fan", {"value":128,"fan":2}, {"value":128,"fan":2}),
    ("backup", {"on":False}, {"on":False}),
    ("refresh", {}, {}),
    ("load", {"tray_id":3}, {"unit":0,"slot":3}),
    ("load", {"tray_id":254}, {"unit":255}),
    ("rfid", {"ams_id":0,"tray_id":3}, {"slot":3,"unit":0}),
    ("material", dict(ams_id=255,tray_id=0,tray_color="ffeeddff",tray_type="PETG",
                      tray_info_idx="GFG99",tray_sub_brands="",setting_id="",nozzle_temp_min=220,nozzle_temp_max=260),
     {"unit":255,"slot":0,"tray_color":"FFEEDDFF"}),
    ("extrude", {"value":-10}, {"value":-10}),
])
async def test_controls(client, action, params, expected):
    client.state.temperatures["nozzle"] = 220
    assert await control(client,4,action,**params)
    req = client.print_channel.call.call_args.args[0]
    assert req["action"] == action and expected.items() <= req.items()


@pytest.mark.asyncio
async def test_guard(client):
    client.state.tray_now = 3
    for a, kw in [("load",dict(tray_id=1)), ("unload",dict(tray_id=2)), ("rfid",dict(ams_id=0,tray_id=3)),
                  ("extrude",dict(value=10)), ("fan",dict(fan=5,value=123))]:
        with pytest.raises(HTTPException):
            await control(client,4,a,**kw)
    client.state.ams_status_main = 2
    with pytest.raises(HTTPException):
        await control(client,4,"unload",tray_id=3)
    client.state.ams_status_main = 0
    client.print_channel.call.assert_not_awaited()
    assert await control(client,4,"unload",tray_id=3)
    client.state.state = "RUNNING"
    with pytest.raises(HTTPException):
        await control(client,4,"load",tray_id=3)


@pytest.mark.asyncio
async def test_stop_checks_item_and_waits_for_report(client):
    item = SimpleNamespace(id=1, printer_id=4, created_at=datetime.now(), waiting_reason="cloud_active",
                           started_at=datetime.now(), status="printing")
    client.state.state = "RUNNING"
    with pytest.raises(HTTPException):
        await stop_cloud_print(client,4,item=item)
    client.print_channel.call.assert_not_awaited()
    client.state.subtask_name = "bb-" + queue_key(item)[:32]
    with patch("backend.app.services.print_control.mark_stopped_by_user") as mark:
        assert await stop_cloud_print(client,4,item=item)
        mark.assert_called_once_with(4)
    assert item.status == "printing"


@pytest.mark.asyncio
async def test_native_and_cloud_fan(client):
    db = AsyncMock()
    db.execute.return_value = Mock()
    db.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(model="P1S")
    local = Mock()
    with patch.object(printers.printer_manager,"get_client",side_effect=[local,client,client]):
        await printers.set_fan_speed(4,"part",50,db=db)
        local.set_fan_speed.assert_called_once_with(1,128)
        await printers.set_fan_speed(4,"part",50,db=db)
        assert client.print_channel.call.call_args.args[0]["value"] == 128
        client.print_channel.call.side_effect = ConnectionError()
        with pytest.raises(HTTPException) as err:
            await printers.set_fan_speed(4,"part",50,db=db)
        assert err.value.status_code == 503


def test_card_capabilities(monkeypatch):
    from backend.app.schemas.printer import PrinterResponse
    from backend.app.services.printer_controls import CLOUD_ACTIONS

    monkeypatch.setenv("BAMBUDDY_CLOUD_QUEUE_SERIAL", "TEST,OTHER")
    response = PrinterResponse.model_construct(ip_address="cloud.invalid", serial_number="TEST")
    assert set(response.control_capabilities) == CLOUD_ACTIONS
    assert "files" not in response.control_capabilities
    response.serial_number = "NOTREGISTERED"
    assert response.control_capabilities == []
    response.ip_address = "192.168.1.1"
    assert response.control_capabilities is None


@pytest.mark.asyncio
async def test_native_motion_and_cloud_no_fallback(client):
    lan = Mock()
    assert await control(lan, 1, "jog", x=1, y=-10)
    lan.send_gcode.assert_called_once_with("G91\nG1 X1.00 Y-10.00 F6000\nG90")
    with pytest.raises(HTTPException) as exc:
        await control(client, 4, "jog", x=1, y=-10)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        await control(client, 4, "files")
    assert exc.value.status_code == 409
    client.print_channel.call.assert_not_called()
