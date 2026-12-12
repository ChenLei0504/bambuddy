"""Linux only. Run exclusively with the offline OBN_TESTING worker."""

import asyncio
import json
import os
import uuid
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.app.services.open_bamboo.transport import status_stream


async def exercise(binary, directory):
    os.environ["BAMBUDDY_CLOUD_QUEUE_SERIAL"] = "EXTRA,01P00C490800270,01P00C490800271"
    requests = [json.loads((directory / name).read_bytes()) for name in ("ams.json", "external.json")]
    for request in requests:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            store.mkdir()
            original = None
            for _ in range(2):
                with tempfile.TemporaryDirectory() as session:
                    (Path(session) / "queue_receipts").symlink_to(store, target_is_directory=True)
                    channels = []
                    async with status_stream(binary, "--queue", session, channels=channels) as rows:
                        inventory = await anext(rows)
                        assert request["device_id"] in {d["device_id"] for d in inventory["devices"]}
                        assert (await anext(rows))["print"]["gcode_state"] == "IDLE"
                        channel = channels[0]

                        paused = asyncio.Event()

                        async def consume(paused):
                            async for row in rows:
                                if row.get("heartbeat"):
                                    continue
                                assert row["device_id"] == "01P00C490800271"
                                assert row["print"]["gcode_state"] == "PAUSE"
                                paused.set()

                        reader = asyncio.create_task(consume(paused))
                        try:
                            control = {"op": "card.control", "device_id": request["device_id"], "action": "light",
                                       "on": True, "key": uuid.uuid4().hex}
                            assert (await channel.call(control))["dispatch"] == "confirmed"
                            for params in ({"action": "speed", "value": 2}, {"action": "fan", "fan": 1, "value": 128},
                                           {"action": "backup", "on": False}, {"action":"refresh"},
                                           {"action":"load","unit":0,"slot":3},{"action":"rfid","unit":0,"slot":2},
                                           {"action":"material","unit":255,"slot":0,"tray_color":"ABCDEF00",
                                            "nozzle_temp_min":210,"nozzle_temp_max":250,"tray_type":"PETG"},
                                           {"action": "bed", "value": 0}, {"action": "nozzle", "value": 200},
                                           {"action": "home"}, *({"action": "jog", "axis": a, "value": v}
                                            for a in "XYZ" for v in (-50, -10, -1, 1, 10, 50))):
                                assert (await channel.call({**control, **params, "key": uuid.uuid4().hex}))["dispatch"] == "confirmed"
                            for bad in ({"action":"extrude","value":10},{"action":"speed","value":5},
                                        {"action":"fan","fan":4,"value":128},{"action":"load","unit":0,"slot":4},
                                        {"action":"home","simulate_reject":True}, {"action": "bed", "value": 101}, {"action": "nozzle", "value": 301},
                                        {"action": "jog", "axis": "X", "value": 51},
                                        {"action": "jog", "axis": "E", "value": 1}, {"action": "pause"}, {"action": "custom"}, {"on": "yes"},
                                        {"device_id": "01P00C490800272"}):
                                try:
                                    await channel.call({**control, **bad})
                                except ConnectionError:
                                    pass
                                else:
                                    raise AssertionError("Unexpected card command accepted")
                            with patch("backend.app.services.open_bamboo.dispatch.time") as clock:
                                clock.monotonic.return_value = -100
                                try:
                                    await channel.call({**request, "key": "expired-test-request"})
                                except ConnectionError as exc:
                                    assert str(exc) == "request_expired"
                                else:
                                    raise AssertionError("Expired submit reached SDK")
                            first, second = await asyncio.gather(channel.call(request), channel.call(request))
                            assert first == second == await channel.lookup(request)
                            assert first["state"] == "accepted" and first["dispatch"] == "not_sent"
                            item = SimpleNamespace(id=35, created_at=datetime(2026, 12, 1))
                            assert await channel.reconcile(item, request["device_id"]) is None
                            delayed = asyncio.create_task(
                                channel.call(
                                    {
                                        "op": "command.get",
                                        "device_id": request["device_id"],
                                        "key": request["key"],
                                        "simulate_delay": True,
                                        "include_job": True,
                                    }
                                )
                            )
                            await asyncio.wait_for(paused.wait(), 2)
                            assert not delayed.done(), "Status message stalled behind command"
                            # A second printer can finish during the first device's 900ms delay.
                            other_control = {**control, "device_id": "01P00C490800271", "key": uuid.uuid4().hex}
                            assert (await channel.call(other_control))["dispatch"] == "confirmed"
                            assert not delayed.done(), "Another printer blocked behind a slow command"
                            assert (await delayed)["job"]["state"] == "pending"
                            if original:
                                assert original == first
                            original = first
                            other = next(r for r in requests if r is not request)
                            try:
                                await channel.call(other)
                            except ConnectionError as exc:
                                assert str(exc) == "idempotency_conflict"
                            else:
                                raise AssertionError("Changed payload with same key accepted")
                            assert first == await channel.lookup(request)
                        finally:
                            reader.cancel()
                            await asyncio.gather(reader, return_exceptions=True)
            log = store / "testuser" / "receipts.jsonl"
            assert len(log.read_bytes().splitlines()) == 1
            print("PASS", request["command"]["payload"]["supply"], "one reservation across worker restart")


if __name__ == "__main__":
    asyncio.run(exercise(sys.argv[1], Path(sys.argv[2])))
