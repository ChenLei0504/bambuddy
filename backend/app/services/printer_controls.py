"""Printer actions supported by the queue integration. Transport chosen once per call."""


def _jog(client, *, axis=None, value=None, x=0, y=0):
    if axis == "Z":
        move = f"G1 Z{value:.2f} F600"
    else:
        axes = " ".join(f"{a}{d:.2f}" for a, d in (("X", x), ("Y", y)) if d)
        if not axes:
            raise ValueError("Missing XY distance")
        move = f"G1 {axes} F6000"
    return client.send_gcode(f"G91\n{move}\nG90")


_NATIVE = {
    "speed": lambda c, value: c.set_print_speed(value),
    "light": lambda c, on: c.set_chamber_light(on),
    "fan": lambda c, fan, value: c.set_fan_speed(fan, value),
    "bed": lambda c, value: c.set_bed_temperature(value),
    "nozzle": lambda c, value, nozzle: c.set_nozzle_temperature(value, nozzle),
    "backup": lambda c, on: c.set_ams_filament_backup(on),
    "load": lambda c, tray_id, extruder_id: c.ams_load_filament(tray_id, extruder_id=extruder_id),
    "unload": lambda c, tray_id: c.ams_unload_filament(tray_id),
    "material": lambda c, **params: c.ams_set_filament_setting(**params),
    "pause": lambda c: c.pause_print(),
    "resume": lambda c: c.resume_print(),
    "jog": _jog,
    "home": lambda c: c.send_gcode("G28"),
    "extrude": lambda c, value: c.send_gcode(f"M83\nG1 E{value:.2f} F300\nM82"),
}

CLOUD_ACTIONS = frozenset({
    "speed", "light", "fan", "bed", "nozzle", "backup", "load", "unload", "material",
    "pause", "resume", "jog", "home", "extrude", "stop", "rfid", "refresh",
})


class InvalidParameter(ValueError):
    pass


def capabilities(host, serial):
    import os

    from .open_bamboo.lifecycle import HOST
    from .open_bamboo.runtime import queue_targets

    if host != HOST:
        return None
    targets = queue_targets(os.getenv("BAMBUDDY_CLOUD_QUEUE_SERIAL"))
    return sorted(CLOUD_ACTIONS) if serial in targets else []


def is_cloud(client):
    from .open_bamboo.client import CloudPrinterClient

    return isinstance(client, CloudPrinterClient)


async def _native_control(client, printer_id, action, **params):
    if action == "stop":
        from .print_control import stop_print_by_user

        return stop_print_by_user(printer_id)
    if action == "refresh":
        from .printer_manager import printer_manager

        return printer_manager.request_status_update(printer_id)
    if action == "rfid":
        return await client.ams_refresh_tray(params["ams_id"], params["tray_id"])
    return _NATIVE[action](client, **params)


async def execute(client, printer_id, action, **params):
    if not is_cloud(client):
        return await _native_control(client, printer_id, action, **params)
    if action not in CLOUD_ACTIONS:
        raise ValueError("Unsupported cloud action")
    if action == "jog" and "x" in params:
        x, y = params.pop("x"), params.pop("y")
        if bool(x) == bool(y):
            raise InvalidParameter("Choose one axis")
        params.update(axis="X" if x else "Y", value=x or y)
    if not client.supports_dispatch or client.queue_printer_id != printer_id:
        raise ValueError("Cloud control is not enabled for this printer")
    if action == "nozzle" and params.pop("nozzle") != 0:
        raise InvalidParameter("Cloud control supports the default nozzle only")
    if not await client.card_control(action, **params):
        raise ConnectionError("Missing cloud receipt")
    if action == "stop":
        from backend.app.services.print_control import mark_stopped_by_user

        mark_stopped_by_user(printer_id)
    if action == "rfid":
        return True, "RFID refresh acknowledged"
    return True
