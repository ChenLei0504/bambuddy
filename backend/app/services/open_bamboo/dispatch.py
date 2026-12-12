"""Single-plate transport for a previously claimed native queue item."""

import asyncio
import hashlib

import json
import re
import time
from pathlib import Path
from zipfile import ZipFile

from .lifecycle import ACTIVE, REVIEW, WAIT, queue_key, task_tag

RECONCILE_TIMEOUT = 1.5


def _color(value):
    raw = (value or "").removeprefix("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", raw):
        raise ValueError("Missing or invalid filament color")
    return "#" + raw.upper()


def prepare(item, serial, file_path, plate, mapping, loaded, *, timelapse):
    """Use the scheduler's effective plate, resolved mapping and native loaded trays."""
    from backend.app.services.filament_requirements import extract_filament_requirements

    if not item.id or not item.created_at or not serial or not isinstance(mapping, list):
        raise ValueError("Missing queue identity or mapping")
    if type(plate) is not int or not 1 <= plate <= 1024:
        raise ValueError("Invalid plate")
    path = Path(file_path).resolve(strict=True)
    with ZipFile(path) as archive:
        if archive.namelist().count(f"Metadata/plate_{plate}.gcode") != 1:
            raise ValueError("Missing or ambiguous plate")
    requirements = extract_filament_requirements(path, plate_id=plate)
    if not requirements:
        raise ValueError("Missing plate filaments")
    materials = []
    modes = set()
    for filament in requirements:
        idx = filament["slot_id"] - 1
        if not 0 <= idx < len(mapping) or type(mapping[idx]) is not int or mapping[idx] < 0:
            raise ValueError("Unresolved filament")
        matches = [tray for tray in loaded if tray["global_tray_id"] == mapping[idx]]
        if len(matches) != 1 or not filament["type"] or matches[0]["type"].upper() != filament["type"].upper():
            raise ValueError("Missing or mismatched tray")
        tray = matches[0]
        if tray.get("color_known") is False:
            raise ValueError("Unknown tray color")
        if tray["is_external"]:
            if mapping[idx] not in (254, 255) or sum(bool(t["is_external"]) for t in loaded) != 1:
                raise ValueError("Ambiguous external spool")
            slot = "external"
            modes.add("external")
        else:
            ams, pos = tray["ams_id"], tray["tray_id"]
            if not (0 <= ams < 4 and 0 <= pos < 4 and ams * 4 + pos == mapping[idx]):
                raise ValueError("Unsupported tray layout")
            slot = f"ams-{ams}-slot-{pos}"
            modes.add("ams")
        materials.append(
            {
                "source_filament_id": str(idx),
                "slot_id": slot,
                "type": filament["type"],
                "profile_id": filament.get("tray_info_idx") or "",
                "source_color": _color(filament["color"]),
                "target_color": _color(tray["color"]),
            }
        )
    if len(modes) != 1:
        raise ValueError("Mixed supply is unsupported")
    key = queue_key(item)
    with path.open("rb") as fp:
        digest = hashlib.file_digest(fp, "sha256").hexdigest()
    payload = {
        "file": {"path": str(path), "sha256": digest, "plate_index": plate},
        "task_tag": task_tag(item),
        "supply": modes.pop(),
        "materials": materials,
        "options": {
            "bed_leveling": bool(item.bed_levelling),
            "flow_calibration": bool(item.flow_cali),
            "timelapse": bool(timelapse),
        },
    }
    return {
        "op": "command.submit",
        "device_id": serial,
        "key": key,
        "command": {"kind": "print", "device_id": serial, "payload": payload},
    }


def confirmed_outcome(receipt):
    """Only terminal evidence. A receipt's 'printing' fallback never proves execution."""
    if receipt.get("dispatch") == "not_sent" and receipt.get("state") in ("failed", "cancelled"):
        return receipt["state"]
    job = receipt.get("job") or {}
    terminal = job.get("terminal") or {}
    if not (
        receipt.get("job_id")
        and receipt.get("device_id")
        and job.get("job_id") == receipt["job_id"]
        and job.get("device_id") == receipt["device_id"]
        and terminal.get("state") == job.get("state")
        and terminal.get("source") == "printer_report"
        and terminal.get("correlation") == "matched"
    ):
        return None
    if job["state"] in ("failed", "cancelled"):
        return job["state"]
    code = terminal.get("error_code")
    if receipt.get("state") != "succeeded" or receipt.get("dispatch") != "confirmed":
        return None
    if job["state"] == "completed" and terminal.get("quiescent") is True and type(code) is int and code == 0:
        return "completed"
    return None


class Rejected(ConnectionError):
    """Explicit API rejection. A conflict can still have an earlier live task."""


class PrintChannel:
    """Multiplex receipts with MQTT frames. Never retry a submit on transport failure."""

    def __init__(self, writer):
        self.writer = writer
        self.pending = {}
        self.closed = False

    def receive(self, row):
        if "reply" not in row:
            return False
        future = self.pending.get(row["reply"])
        if future is not None and not future.done():
            if row.get("error"):
                future.set_exception(Rejected(row["error"]))
            else:
                future.set_result(row.get("receipt"))
        return True

    def close(self):
        self.closed = True
        for future in self.pending.values():
            if not future.done():
                future.set_exception(ConnectionError("Unknown dispatch outcome"))

    async def call(self, request):
        import uuid

        if self.closed:
            raise ConnectionError("Cloud channel closed")
        if request["op"] == "command.submit":
            request = {**request, "deadline": time.monotonic() + 12}
        if request["op"] == "card.control":
            request = {**request, "deadline": time.monotonic() + 5}
        token = uuid.uuid4().hex
        data = json.dumps(dict(request, request_id=token), ensure_ascii=False).encode() + b"\n"
        if len(data) > 65536:
            raise ValueError("Oversized print request")
        future = asyncio.get_running_loop().create_future()
        self.pending[token] = future
        try:
            async with asyncio.timeout(15):
                self.writer.write(data)
                await self.writer.drain()
                receipt = await future
        finally:
            self.pending.pop(token, None)
        if (
            not isinstance(receipt, dict)
            or receipt.get("kind") != (request["action"] if request["op"] == "card.control" else "print")
            or receipt.get("device_id") != request["device_id"]
            or receipt.get("idempotency_key") != request["key"]
            or not receipt.get("command_id")
        ):
            raise ConnectionError("Unverified dispatch outcome")
        return receipt

    async def lookup(self, request):
        return await self.call({"op": "command.get", "key": request["key"], "device_id": request["device_id"]})

    async def reconcile(self, item, serial):
        key = queue_key(item)
        result = await self.call({"op": "command.get", "key": key, "device_id": serial, "include_job": True})
        job = result.get("job") or {}
        if (
            not result.get("job_id")
            or job.get("job_id") != result["job_id"]
            or job.get("device_id") != serial
            or job.get("task_tag") != task_tag(item)
        ):
            raise ConnectionError("Unverified cloud job")
        return confirmed_outcome(result)


async def dispatch_claimed(scheduler, db, item, client, prepared):
    """The scheduler already reserved this job. Never run the LAN retry watchdog."""
    from sqlalchemy import select

    from backend.app.models.print_queue import PrintQueueItem

    # An archive write can yield after the native pending -> printing claim.
    current = await db.scalar(
        select(PrintQueueItem.id).where(
            PrintQueueItem.id == item.id,
            PrintQueueItem.status == "printing",
            PrintQueueItem.printer_id == item.printer_id,
            PrintQueueItem.billing_run_id == item.billing_run_id,
        )
    )
    if current is None:
        return
    await db.commit()
    reason = WAIT
    try:
        receipt = await client.submit_prepared(scheduler, item, prepared)
    except (OSError, ValueError, RuntimeError):
        # Includes disconnect, timeout and idempotency conflicts. An earlier
        # submission can still be running. Only query that same key from here.
        reason = REVIEW
    else:
        if receipt.get("dispatch") == "not_sent" and receipt.get("state") in ("failed", "cancelled"):
            await scheduler._fail_dispatch(db, item, "Open Bamboo did not send this job")
            return
        if receipt.get("dispatch") == "may_have_been_sent":
            reason = REVIEW
    scheduler._unconfirmed_expected_print.pop(item.id, None)
    scheduler._unconfirmed_budget_reservations.discard(item.id)
    scheduler._unconfirmed_print_user.pop(item.id, None)
    if reason == REVIEW:
        await _transition(db, item, waiting_reason=reason)
        await db.commit()


async def _transition(db, item, **values):
    from sqlalchemy import update

    from backend.app.models.print_queue import PrintQueueItem

    result = await db.execute(
        update(PrintQueueItem)
        .where(
            PrintQueueItem.id == item.id,
            PrintQueueItem.status == "printing",
            PrintQueueItem.billing_run_id == item.billing_run_id,
            PrintQueueItem.waiting_reason == item.waiting_reason,
        )
        .values(**values)
    )
    return result.rowcount == 1


async def reconcile_claimed(db, item, client):
    """Never consume a previous FINISH or an unrelated printer job."""
    from datetime import UTC, datetime

    from .client import CloudPrinterClient

    if not isinstance(client, CloudPrinterClient) or not client.supports_dispatch:
        return False
    now = datetime.now(UTC)
    state = client.state
    if (
        client.check_staleness()
        and state.state in ("RUNNING", "PREPARE", "PAUSE")
        and state.subtask_name == task_tag(item)
    ):
        if item.started_at is None:
            return await _transition(db, item, started_at=now, waiting_reason=ACTIVE)
        return False
    try:
        # The native sweep runs before all printers are scheduled. Only limit
        # the read here. Never cancel or retry a submit on a slow lookup.
        async with asyncio.timeout(RECONCILE_TIMEOUT):
            outcome = await client.reconcile_plate(item)
    except (OSError, ValueError, RuntimeError):
        if item.waiting_reason == WAIT and item.dispatching_at is None:
            return await _transition(db, item, waiting_reason=REVIEW)
        return False
    # An upload can overlap the preceding plate's retained FINISH.
    if outcome == "completed" and (
        item.started_at is None or item.waiting_reason != ACTIVE
    ):
        if item.waiting_reason == WAIT:
            return await _transition(db, item, waiting_reason=REVIEW)
        return False
    if outcome == "completed" and getattr(item, "cloud_plate_action", None) == "swap":
        from .plates import book

        if not await book(db, item):
            return False
    if outcome in ("completed", "cancelled", "failed"):
        return await _transition(db, item, status=outcome, completed_at=now, waiting_reason=None)
    return False
