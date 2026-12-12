"""Cloud inventory tied to the caller's application lifespan."""

import asyncio
import json
import logging
import tempfile
from contextlib import ExitStack, asynccontextmanager, suppress
from pathlib import Path

from sqlalchemy import select

from backend.app.models.printer import Printer

from .transport import status_stream


def queue_targets(value):
    if not value:
        return frozenset()
    serials = value.split(",")
    if any(not (s.isascii() and s.isalnum()) for s in serials):
        raise ValueError("Expected comma-separated cloud printer serials")
    return frozenset(serials)


def queue_signing_config(directory):
    settings = []
    for part in ("cert", "key", "crl"):
        path = directory / f"slicer_{part}.pem"
        if not path.is_file() or not path.stat().st_size:
            raise ValueError("Cloud queue signing material missing")
        settings.append(f"slicer_{part}_pem = {path}")
    return settings


@asynccontextmanager
async def preview_session(source, *, receipt_dir=None):
    """Read an existing CN login without sharing writable state or rotating tokens."""
    with tempfile.TemporaryDirectory(prefix="bb-cloud-") as directory:
        data = source if isinstance(source, dict) else json.loads(Path(source).read_bytes())
        if data.get("region") != "CN" or not data.get("access_token") or not data.get("user_id"):
            raise ValueError("Expected a signed-in CN session")
        selected = {k: data[k] for k in ("region", "user_id", "access_token", "expires_at")}
        config = Path(directory)
        settings = ["block_cloud = 0"]
        if receipt_dir is not None:
            # Docker binds only these three files read-only from the existing account.
            # Keep them outside the temporary session and never copy private keys.
            settings.extend(queue_signing_config(Path("/run/bambuddy-signing")))
        (config / "obn.conf").write_text("\n".join(settings) + "\n")
        if receipt_dir is not None:
            store = Path(receipt_dir).resolve(strict=True)
            if not store.is_dir() or not str(data["user_id"]).isalnum():
                raise ValueError("Invalid cloud receipt directory or account")
            (config / "queue_receipts").symlink_to(store, target_is_directory=True)
        auth = config / "obn.auth.json"
        auth.touch(mode=0o600)
        auth.write_text(json.dumps(selected))
        del data, selected
        yield config


@asynccontextmanager
async def cloud_inventory(manager, binary, session_dir, *, registered=None, register=None, queue_serial=None):
    """Transient negative IDs are reserved for the standalone probe."""
    targets = queue_targets(queue_serial)
    queue = bool(targets)
    if queue and (register is None or not (Path(session_dir) / "queue_receipts").is_symlink()):
        raise ValueError("Dispatch requires registered printers and persistent receipts")
    channels = []
    stream = (
        status_stream(binary, "--queue", str(session_dir), channels=channels)
        if queue
        else status_stream(binary, "--discover", str(session_dir))
    )
    async with stream as rows:
        inventory = (await anext(rows)).get("devices")
        if not isinstance(inventory, list) or not inventory:
            raise ValueError("Missing cloud inventory")
        if register is not None:
            registered = await register(inventory)
        with ExitStack() as stack:
            clients = {}
            printers = {}
            seen = set()
            for index, item in enumerate(inventory, 1):
                serial = item.get("device_id")
                if not isinstance(serial, str) or not serial or serial in seen:
                    raise ValueError("Invalid cloud inventory")
                seen.add(serial)
                if registered is not None and serial not in registered:
                    continue
                printer = (
                    registered[serial]
                    if registered is not None
                    else Printer(
                        id=-index,
                        serial_number=serial,
                        name=item.get("name") or f"Cloud {index}",
                        model=(item.get("model") or "").removeprefix("Bambu Lab "),
                    )
                )
                clients[serial] = stack.enter_context(manager.observe_cloud(printer))
                if serial in targets:
                    clients[serial].queue_printer_id = printer.id
                    clients[serial].print_channel = channels[0]
                printers[printer.id] = printer
            if not clients:
                raise ValueError("No active registered printers match the signed-in account")

            async def receive():
                try:
                    async for row in rows:
                        client = clients.get(row.get("device_id"))
                        if client:
                            client.ingest(row)
                        for entry in clients.values():
                            entry.check_staleness()
                    raise ConnectionError("Cloud worker closed")
                finally:
                    for entry in clients.values():
                        entry.offline()

            task = asyncio.create_task(receive(), name="cloud-inventory")
            try:
                yield printers, task
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


@asynccontextmanager
async def registered_preview(manager, db, source, binary="/usr/local/bin/bambuddy_status"):
    result = await db.execute(select(Printer).where(Printer.is_active.is_(True)))
    registered = {printer.serial_number: printer for printer in result.scalars().all()}
    async with (
        preview_session(source) as session,
        cloud_inventory(manager, binary, session, registered=registered) as (printers, task),
    ):

        def report_exit(finished):
            if not finished.cancelled() and finished.exception():
                logging.error("Cloud status worker stopped. Preview printers are offline.")

        task.add_done_callback(report_exit)
        yield printers
