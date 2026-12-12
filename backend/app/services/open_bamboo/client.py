"""Consume native push_status through Bambuddy's own parser, without connecting MQTT."""

import time
from copy import deepcopy

from backend.app.services.bambu_mqtt import BambuMQTTClient

from .transport import status_stream


class CloudPrinterClient(BambuMQTTClient):
    """Native parser and callbacks; only the account worker owns a network connection."""

    @property
    def supports_dispatch(self):
        return bool(
            self.queue_printer_id and self.print_channel and not self.print_channel.closed and not self._detached
        )

    print_channel = None
    queue_printer_id = None

    def __init__(self, serial, model, on_state_change=None, **callbacks):
        self.serial = serial
        self._model = model
        self._callbacks = dict(callbacks, on_state_change=on_state_change)
        self.reset()

    def reset(self):
        super().__init__("", self.serial, "", self._model, **self._callbacks)
        self._generation = -1
        self._frame = 0
        self._expires = 0.0
        self._detached = False

    def connect(self, loop=None):
        # The first device report, not SDK startup, marks the printer online.
        return False

    def disconnect(self, timeout=0):
        self._detached = True
        self.offline()

    async def prepare_plate(self, scheduler, item, path, plate, mapping, *, timelapse):
        import asyncio

        from .dispatch import prepare

        channel = self.print_channel
        if not channel or self._detached or not self.check_staleness():
            raise ConnectionError("No active queue transport")
        if (
            not self.queue_printer_id
            or item.printer_id != self.queue_printer_id
            or item.status not in ("pending", "printing")
        ):
            raise ValueError("Expected a claimed task for this printer")
        loaded = scheduler._build_loaded_filaments(self.state)
        request = await asyncio.to_thread(prepare, item, self.serial, path, plate, mapping, loaded, timelapse=timelapse)
        if (
            channel is not self.print_channel
            or self._detached
            or not self.check_staleness()
            or self.state.state not in ("IDLE", "FINISH")
            or loaded != scheduler._build_loaded_filaments(self.state)
        ):
            raise ConnectionError("Printer changed during preparation")
        return request, loaded, channel

    async def submit_prepared(self, scheduler, item, prepared):
        request, loaded, channel = prepared
        if item.status != "printing" or item.printer_id != self.queue_printer_id:
            raise ValueError("Expected a claimed queue item")
        if not self.check_staleness() or self._detached or self.state.state not in ("IDLE", "FINISH"):
            raise ConnectionError("Printer changed before dispatch")
        if channel is not self.print_channel or loaded != scheduler._build_loaded_filaments(self.state):
            raise ConnectionError("Supply changed before dispatch")
        return await channel.call(request)

    async def submit_plate(self, scheduler, item, path, plate, mapping, *, timelapse):
        request = await self.prepare_plate(scheduler, item, path, plate, mapping, timelapse=timelapse)
        return await self.submit_prepared(scheduler, item, request)

    async def reconcile_plate(self, item):
        channel = self.print_channel
        if not channel or self._detached or not self.queue_printer_id or item.printer_id != self.queue_printer_id:
            raise ConnectionError("No matching queue transport")
        outcome = await channel.reconcile(item, self.serial)
        if channel is not self.print_channel or self._detached:
            raise ConnectionError("Cloud session replaced")
        return outcome

    async def card_control(self, action, *, on=None, value=None, axis=None, **params):
        import asyncio
        import re
        import uuid

        if not self.supports_dispatch or not self.check_staleness():
            raise ConnectionError("Cloud control unavailable")
        channel = self.print_channel
        request = {"op": "card.control", "key": uuid.uuid4().hex, "device_id": self.serial, "action": action}
        if action in ("load", "unload", "rfid", "material", "extrude", "backup", "speed", "fan", "refresh"):
            from .controls import encode_control

            request.update(encode_control(self, action, value=value, on=on, **params))
        elif action == "light" and type(on) is bool:
            request["on"] = on
        elif action in ("bed", "nozzle"):
            if type(value) is not int or not 0 <= value <= (100 if action == "bed" else 300):
                raise ValueError("Temperature out of range")
            request["value"] = value
        elif action in ("jog", "home"):
            if self.state.state not in ("IDLE", "FINISH"):
                raise ValueError("Movement requires an idle printer")
            if action == "jog":
                if axis not in ("X", "Y", "Z") or type(value) not in (int, float) or abs(value) not in (1, 10, 50):
                    raise ValueError("Select one axis and a 1, 10 or 50 mm step")
                request.update(axis=axis, value=int(value))
        else:
            states = {"pause": ("RUNNING",), "resume": ("PAUSE",), "stop": ("RUNNING", "PAUSE", "PREPARE")}
            tag = self.state.subtask_name or ""
            if self.state.state not in states.get(action, ()) or not re.fullmatch(r"bb-[0-9a-f]{32}", tag):
                raise ValueError("No matching active print")
            request["tag"] = tag
        async with asyncio.timeout(15):
            receipt = await channel.call(request)
        if (channel is not self.print_channel or self._detached or
                receipt.get("state") != "succeeded" or receipt.get("dispatch") != "confirmed"):
            raise ConnectionError("Publish not confirmed")
        return True

    def start_print(self, *args, **kwargs):
        return False

    def stop_print(self):
        return False

    def pause_print(self):
        return False

    def resume_print(self):
        return False

    def request_status_update(self):
        return False

    def offline(self):
        self._expires = 0.0
        if self.state.connected:
            self.state.connected = False
            if self.on_state_change:
                self.on_state_change(self.state)

    def check_staleness(self):
        if time.monotonic() >= self._expires:
            self.offline()
        return self.state.connected

    def ingest(self, row):
        if self._detached or row.get("device_id") != self.serial:
            return False
        self.check_staleness()
        age = row.get("age_ms")
        data = row.get("print")
        if (
            row.get("online") is not True
            or type(age) not in (int, float)
            or not 0 <= age < BambuMQTTClient.STALE_TIMEOUT * 1000
            or not isinstance(data, dict)
            or data.get("command") != "push_status"
        ):
            self.offline()
            return False
        gen = row.get("generation")
        seq = row.get("frame")
        if not (
            isinstance(gen, str)
            and gen.startswith("g")
            and gen[1:].isdecimal()
            and isinstance(seq, str)
            and seq.isdecimal()
            and 0 < len(seq) <= 20
            and len(gen) <= 21
        ):
            return False
        key = (int(gen[1:]), int(seq))
        if key <= (self._generation, self._frame):
            return False
        if key[0] != self._generation:
            self.reset()
        self._generation, self._frame = key
        self._expires = time.monotonic() + BambuMQTTClient.STALE_TIMEOUT - age / 1000
        self.state.connected = True
        try:
            before = (self.state.state, self.state.subtask_name)
            self._process_message({"print": deepcopy(data)})
            if self.queue_printer_id and before != (self.state.state, self.state.subtask_name):
                from backend.app.services.print_scheduler import scheduler

                scheduler.notify_cloud_state_change()
        except Exception:
            self.offline()
            raise
        return True


async def observe(binary, session_dir, clients):
    """One private worker per account. Fail offline on disconnect or cancellation."""
    if not clients or any(k != v.serial for k, v in clients.items()):
        raise ValueError("Expected a nonempty, serial-keyed set of printers")
    for client in clients.values():
        client.reset()
    try:
        async with status_stream(binary, "--session", str(session_dir), *clients) as rows:
            async for row in rows:
                client = clients.get(row.get("device_id"))
                if client:
                    client.ingest(row)
                for other in clients.values():
                    other.check_staleness()
    finally:
        for client in clients.values():
            client.offline()
