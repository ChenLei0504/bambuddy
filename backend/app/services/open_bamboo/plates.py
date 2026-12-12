"""Prepare native plate changes for the cloud transport, without a second queue."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

from sqlalchemy import or_, select, update

from backend.app.core.config import settings
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import plate_changer
from backend.app.utils.threemf_tools import inject_gcode_into_3mf

from .lifecycle import ACTIVE, queue_key, task_tag


def staged_path(item):
    return Path(settings.base_dir) / ".cloud-plates" / (queue_key(item) + ".3mf")


def _inject(source, plate, start, end, destination):
    import shutil

    target = f"Metadata/plate_{plate}.gcode"
    with ZipFile(source) as archive:
        if archive.namelist().count(target) != 1:
            raise ValueError("Missing or ambiguous plate for G-code injection")
    path = inject_gcode_into_3mf(source, plate, start or None, end or None)
    if not path:
        raise ValueError("换板代码注入失败，未发送原文件")
    try:
        destination.parent.mkdir(mode=0o700, exist_ok=True)
        shutil.move(str(path), destination)
    finally:
        Path(path).unlink(missing_ok=True)
    return destination


async def next_job(db, item):
    # Never use another printer or a held job.
    return await db.scalar(select(PrintQueueItem.id).where(
        PrintQueueItem.printer_id == item.printer_id,
        PrintQueueItem.id != item.id,
        PrintQueueItem.status == "pending",
        PrintQueueItem.manual_start.is_(False),
        PrintQueueItem.target_model.is_(None),
        or_(PrintQueueItem.scheduled_time.is_(None), PrintQueueItem.scheduled_time <= datetime.now(UTC)),
    ).limit(1))


async def cleanup(db):
    """Keep the prepared 3MF through asynchronous upload, including worker restarts."""
    directory = Path(settings.base_dir) / ".cloud-plates"
    if not directory.is_dir() or directory.is_symlink():
        return
    files = list(directory.glob("*.3mf"))
    if not files:
        return
    # List first so a concurrent preparation cannot appear after the DB snapshot.
    rows = (await db.execute(select(PrintQueueItem.id, PrintQueueItem.created_at).where(
        or_(PrintQueueItem.status == "printing", PrintQueueItem.dispatching_at.is_not(None))
    ))).all()
    active = {queue_key(row) for row in rows}
    for file in files:
        if len(file.stem) == 64 and all(c in "0123456789abcdef" for c in file.stem) and file.stem not in active:
            file.unlink(missing_ok=True)


async def prepare(scheduler, db, printer, item, path, plate):
    from backend.app.services.gcode_snippets import resolve
    from backend.app.services.print_scheduler import load_plate_clear_policy

    if not printer.plate_capacity and not item.gcode_injection:
        return path, None
    override, required = await load_plate_clear_policy(db, printer.id)
    if override is False or (override is None and not required):
        raise ValueError("请开启全局热床清空确认，并将打印机设为使用设置，以保留最后一盘")
    if not item.gcode_injection:
        return path, "swap" if item.clears_plate else "retain"
    if item.clears_plate:
        raise ValueError("文件已标记自动清板，请勿重复注入换板动作")
    if not printer.plate_capacity:
        raise ValueError("请先在编辑打印机中设置换板器容量")
    raw = await scheduler._get_setting(db, "gcode_snippets")
    snippets = json.loads(raw or "{}")
    config = resolve(snippets, printer)
    if not isinstance(config, dict) or not config:
        raise ValueError("请先为本机型号配置换板结束 G-code")
    if any(not isinstance(config.get(k) or "", str) for k in ("start_gcode", "end_gcode")):
        raise ValueError("换板代码格式错误")
    start = (config.get("start_gcode") or "").strip()
    end = (config.get("end_gcode") or "").strip()
    if not any(line.split(";")[0].strip() for line in end.splitlines()):
        raise ValueError("换板结束 G-code 不能为空或只有注释")
    following = await next_job(db, item)
    swap = following is not None and not item.auto_off_after
    if not swap and not start:
        return path, "retain"
    staged = await asyncio.to_thread(_inject, path, plate, start, end if swap else "", staged_path(item))
    return staged, "swap" if swap else "retain"


async def book(db, item):
    """Reserve the native decrement once across FINISH and receipt recovery."""
    if item.cloud_plate_action == "spent":
        return True
    if item.cloud_plate_action != "swap" or item.waiting_reason != ACTIVE or not item.started_at:
        return False
    claimed = await db.scalar(
        update(PrintQueueItem).where(
            PrintQueueItem.id == item.id,
            PrintQueueItem.status == "printing",
            PrintQueueItem.billing_run_id == item.billing_run_id,
            PrintQueueItem.waiting_reason == ACTIVE,
            PrintQueueItem.cloud_plate_action == "swap",
        ).values(cloud_plate_action="spent").returning(PrintQueueItem.id)
    )
    if claimed is None:
        await db.refresh(item)
        return item.cloud_plate_action == "spent"
    row = await plate_changer.decrement(db, item.printer_id)
    await db.commit()
    if row:
        await plate_changer.broadcast_count(item.printer_id, row)
    return True


async def on_finish(db, printer_id, observed):
    """None leaves non-managed jobs to the native completion handler."""
    items = (await db.scalars(select(PrintQueueItem).where(
        PrintQueueItem.status == "printing", PrintQueueItem.printer_id == printer_id,
        PrintQueueItem.cloud_plate_action.is_not(None),
    ))).all()
    if not items:
        # The receipt sweep may have closed the row before this callback ran.
        latest = await db.scalar(select(PrintQueueItem).where(
            PrintQueueItem.printer_id == printer_id,
            PrintQueueItem.status == "completed",
        ).order_by(PrintQueueItem.completed_at.desc()).limit(1))
        if latest and latest.cloud_plate_action and observed == task_tag(latest):
            return latest.cloud_plate_action == "spent"
        return None
    if len(items) != 1 or observed != task_tag(items[0]):
        return False
    return await book(db, items[0])
