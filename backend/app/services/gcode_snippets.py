"""Resolve injection settings only after the scheduler has chosen a printer."""

Y40_MARKER = "; BB-A1-Y40-V1"
DEVICE_PREFIX = "@device:"


class DeviceSnippetError(ValueError):
    pass


def validate_device(key, entry):
    if not key.removeprefix(DEVICE_PREFIX).strip() or not isinstance(entry, dict):
        raise DeviceSnippetError("Invalid printer G-code configuration")
    if entry.get("mode") not in ("custom", "disabled"):
        raise DeviceSnippetError("Unknown printer G-code mode")
    if not isinstance(entry.get("model"), str) or not entry["model"].strip():
        raise DeviceSnippetError("Missing printer model")
    for field in ("start_gcode", "end_gcode"):
        if not isinstance(entry.get(field, ""), str):
            raise DeviceSnippetError("Invalid printer G-code text")


def resolve(snippets, printer):
    if not isinstance(snippets, dict):
        raise DeviceSnippetError("Invalid G-code configuration")
    key = DEVICE_PREFIX + (getattr(printer, "serial_number", "") or "").strip()
    if key not in snippets:
        default = snippets.get(printer.model, {})
        if isinstance(default, dict) and any(Y40_MARKER in str(default.get(k)) for k in ("start_gcode", "end_gcode")):
            raise DeviceSnippetError("Y40 仅支持指定 A1 的独立结束代码，请勿设为型号默认")
        return default
    entry = snippets[key]
    validate_device(key, entry)
    if entry["mode"] == "disabled":
        raise DeviceSnippetError("本机已禁用注入，请取消任务的 G-code 注入选项")
    if entry["model"] != printer.model:
        raise DeviceSnippetError("打印机型号已变更，请重新配置本机 G-code")
    if not any(entry.get(field, "").strip() for field in ("start_gcode", "end_gcode")):
        raise DeviceSnippetError("本机独立 G-code 为空，请先完成配置")
    start = entry.get("start_gcode", "").strip()
    end = entry.get("end_gcode", "").strip()
    if Y40_MARKER in start or Y40_MARKER in end:
        if start or entry["model"] != "A1" or not end.startswith(Y40_MARKER):
            raise DeviceSnippetError("Y40 仅适用于 A1 独立结束代码，开始代码请留空")
    return entry
