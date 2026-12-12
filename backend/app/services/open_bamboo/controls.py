"""Translate supported single-nozzle card actions using Bambuddy's tray layout."""

from backend.app.services.bambu_mqtt import change_filament_wire_ids, wire_tray_color


def encode_control(client, action, *, value=None, on=None, **args):
    state = client.state
    if action == "refresh":
        return {}
    if action == "speed":
        if type(value) is not int or not 1 <= value <= 4:
            raise ValueError("Invalid speed mode")
        return {"value": value}
    if action == "fan":
        fan = args["fan"]
        if fan not in (1, 2, 3, 10) or type(value) is not int or not 0 <= value <= 255:
            raise ValueError("Invalid fan or PWM")
        if fan != 1 and client._model in ("A1", "A1 mini"):
            raise ValueError("当前机型不支持该风扇")
        return {"fan": fan, "value": value}

    units = {str(u.get("id")): u for u in (state.raw_data or {}).get("ams", []) if isinstance(u, dict)}
    if action == "backup":
        if type(on) is not bool or not units:
            raise ValueError("未检测到 AMS")
        return {"on": on}
    if state.state not in ("IDLE", "FINISH"):
        raise ValueError("只能在打印机空闲时操作耗材")
    if state.ams_status_main:
        raise ValueError("供料系统正忙，请等待当前操作完成")
    if action == "extrude":
        if type(value) not in (int, float) or abs(value) not in (1, 10, 50):
            raise ValueError("请选择 1、10 或 50 mm")
        if not 180 <= float(state.temperatures.get("nozzle") or 0) <= 300:
            raise ValueError("喷嘴未达到进退料温度，请先检查耗材和喷嘴温度")
        return {"value": int(value)}

    tray = args.get("tray_id")
    if action in ("load", "unload"):
        if args.get("extruder_id") not in (None, 0):
            raise ValueError("仅支持默认挤出机")
        if action == "unload":
            if tray is not None and tray != state.tray_now:
                raise ValueError("当前装载的耗材与所选槽位不符")
            tray = state.tray_now
        if tray == 254:
            return {"unit": 255, "slot": 254}
        if type(tray) is not int or not 0 <= tray < 16:
            raise ValueError("未检测到有效的已选耗材")
        unit, slot, _ = change_filament_wire_ids(tray, client.tray_layout)
    elif action in ("material", "rfid"):
        unit, _, slot = client._filament_setting_wire_ids(args["ams_id"], tray)
    else:
        raise ValueError("Unsupported control")

    if unit != 255 or action != "material":
        if unit not in range(4) or slot not in range(4) or str(unit) not in units:
            raise ValueError("未检测到对应的 AMS 槽位")
        slots = units[str(unit)].get("tray") or []
        selected = next((t for t in slots if str(t.get("id")) == str(slot)), None)
        if selected is None or (action == "load" and selected.get("exists") is False):
            raise ValueError("所选槽位不可用")
    result = {"unit": unit, "slot": slot}
    if action == "rfid" and state.tray_now != 255:
        raise ValueError("重新读取 RFID 前请先退料")
    if action == "material":
        result.update({k: args[k] for k in ("tray_info_idx", "tray_type", "tray_sub_brands", "setting_id",
                                            "nozzle_temp_min", "nozzle_temp_max")})
        color = wire_tray_color(args["tray_color"])
        result["tray_color"] = color + "FF" if len(color) == 6 else color
    return result
