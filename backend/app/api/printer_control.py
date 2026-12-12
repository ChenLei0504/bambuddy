"""Shared API control routing. Never fall back to LAN after a cloud attempt."""

from fastapi import HTTPException

from backend.app.services.printer_controls import InvalidParameter, execute, is_cloud


async def control(client, printer_id, action, **params):
    from backend.app.services.open_bamboo.dispatch import Rejected

    try:
        return await execute(client, printer_id, action, **params)
    except InvalidParameter as exc:
        raise HTTPException(400, str(exc)) from exc
    except Rejected as exc:
        reason = str(exc)
        if reason.startswith("device_error_") and reason[13:].isdigit():
            raise HTTPException(409, f"打印机拒绝了指令，错误码 {reason[13:]}") from exc
        details = {
            "unsupported_step": "本机云端点动支持 1 或 10 毫米，请切换步长。",
            "device_rejected": "打印机拒绝了指令，请查看机身提示。",
            "not_idle": "请在打印机空闲时操作。",
            "cold_nozzle": "喷嘴未达到进退料温度。",
            "invalid_control_value": "参数超出当前机型支持的范围。",
            "stale_control": "设备状态未及时更新，指令未下发。",
            "no_device_ack": "未收到设备确认，请检查机身状态，勿重复点击。",
        }
        raise HTTPException(409, details.get(reason, "云端指令未确认，请检查设备状态。")) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(503, "Cloud command not confirmed. Check printer status.") from exc


async def stop_cloud_print(client, printer_id, *, item):
    from backend.app.services.open_bamboo.lifecycle import matches_active

    if not is_cloud(client) or item.printer_id != printer_id or not matches_active(item, client.state.subtask_name):
        raise HTTPException(409, "当前设备任务与队列记录不符，未发送停止指令。")
    return await control(client, printer_id, "stop")
