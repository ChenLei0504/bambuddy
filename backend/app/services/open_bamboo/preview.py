"""Single-account, dedicated preview. Never run a dispatcher or create LAN clients."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

import httpx
from fastapi.responses import JSONResponse
from sqlalchemy import select

from backend.app.core.database import async_session
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.bambu_cloud import BAMBU_API_BASE_CN
from backend.app.services.bambu_cloud_credentials import get_stored_token

from .runtime import cloud_inventory, preview_session

from .lifecycle import HOST
OWNER = "open_bamboo_preview_owner"
logger = logging.getLogger(__name__)


async def web_credentials():
    async with async_session() as db:
        token, _, region = await get_stored_token(db)
    if not token or region != "china":
        return None
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        response = await client.get(
            f"{BAMBU_API_BASE_CN}/v1/user-service/my/profile", headers={"Authorization": f"Bearer {token}"}
        )
        response.raise_for_status()
        profile = response.json()
    uid = str(profile.get("uidStr") or profile.get("uid") or "")
    if not uid.isdecimal():
        raise ValueError("Cloud profile missing account identifier")
    # A short-lived local snapshot. Only the provider decides token validity.
    expiry = datetime.now(UTC) + timedelta(hours=1)
    return {"region": "CN", "access_token": token, "user_id": uid, "expires_at": expiry.strftime("%Y-%m-%dT%H:%M:%SZ")}


async def import_inventory(db, owner, inventory, *, mixed=False):
    """Keep stable native printer IDs. Do not adopt LAN records or switch accounts."""
    saved = await db.scalar(select(Settings).where(Settings.key == OWNER))
    existing = list((await db.scalars(select(Printer))).all())
    lan_serials = {p.serial_number for p in existing if p.ip_address != HOST}
    existing = [p for p in existing if p.ip_address == HOST]
    if (saved and saved.value != owner) or (not saved and existing) or (lan_serials and not mixed):
        raise ValueError("Use a dedicated preview database for this account")
    if not saved:
        db.add(Settings(key=OWNER, value=owner))
    by_serial = {p.serial_number: p for p in existing}
    selected = {}
    for item in inventory:
        serial = item.get("device_id")
        if not isinstance(serial, str) or not serial.isalnum() or len(serial) > 50 or serial in selected:
            raise ValueError("Invalid cloud device identifier")
        if serial in lan_serials:
            continue
        printer = by_serial.get(serial)
        if printer is None:
            printer = Printer(serial_number=serial, ip_address=HOST, access_code="", auto_archive=False)
            db.add(printer)
        elif mixed and not printer.is_active:
            continue
        printer.name = (item.get("name") or f"Cloud {serial[-4:]}")[:100]
        printer.model = (item.get("model") or "").removeprefix("Bambu Lab ")[:50]
        printer.is_active = True
        selected[serial] = printer
    for serial, printer in by_serial.items():
        if serial not in selected:
            printer.is_active = False
    await db.commit()
    return selected


class CloudSession:
    def __init__(
        self,
        manager,
        source,
        binary="/usr/local/bin/bambuddy_status",
        *,
        mixed=False,
        queue_serial=None,
        receipt_dir=None,
    ):
        from .runtime import queue_targets

        if queue_targets(queue_serial) and (not mixed or not receipt_dir):
            raise ValueError("Cloud dispatch requires a registered printer and persistent receipt storage")
        self.queue_serial = queue_serial
        self.receipt_dir = receipt_dir if queue_serial else None
        self.mixed = mixed
        self.manager = manager
        self.source = source
        self.binary = binary
        self.changed = asyncio.Event()
        self.ids = set()

    async def run(self):
        delay = 5
        while True:
            self.changed.clear()
            try:
                credentials = await web_credentials() if self.source == "web" else self.source
                if not credentials:
                    await self.changed.wait()
                    continue
                async with preview_session(credentials, receipt_dir=self.receipt_dir) as session:

                    async def register(inventory):
                        owner = str(json.loads((session / "obn.auth.json").read_bytes())["user_id"])
                        async with async_session() as db:
                            return await import_inventory(db, owner, inventory, mixed=self.mixed)

                    async with cloud_inventory(
                        self.manager, self.binary, session, register=register, queue_serial=self.queue_serial
                    ) as (
                        printers,
                        task,
                    ):
                        self.ids = set(printers)
                        signal = asyncio.create_task(self.changed.wait())
                        try:
                            await asyncio.wait({task, signal}, return_when=asyncio.FIRST_COMPLETED)
                            if task.done():
                                await task
                            delay = 5
                        finally:
                            signal.cancel()
                            with suppress(asyncio.CancelledError):
                                await signal
            except Exception as exc:
                logger.warning("Cloud preview unavailable (%s), retry in %ss", type(exc).__name__, delay)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), delay)
                delay = min(300, delay * 2)
            finally:
                self.ids.clear()


@asynccontextmanager
async def start_cloud(app, manager, source, *, mixed=False, queue_serial=None, receipt_dir=None):
    if mixed and source == "web":
        raise ValueError("Mixed mode requires a dedicated service account file")
    preview = CloudSession(manager, source, mixed=mixed, queue_serial=queue_serial, receipt_dir=receipt_dir)
    if not mixed:
        app.state.cloud_preview = preview
    worker = asyncio.create_task(preview.run(), name="cloud-preview")
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
        if not mixed:
            del app.state.cloud_preview


async def preview_guard(request, call_next):
    preview = request.app.state.cloud_preview
    # The dashboard requests a short-lived ticket even with local auth off.
    dashboard = request.method == "POST" and request.url.path == "/api/v1/auth/ws-token"
    if request.method == "POST" and request.url.path == "/api/v1/auth/setup":
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        # Let the native handler check existing auth and persist the choice.
        # Preview has no admin login or account editing endpoints.
        dashboard = isinstance(body, dict) and body.get("auth_enabled") is False
    login = (
        request.method == "POST"
        and preview.source == "web"
        and request.url.path
        in {
            "/api/v1/cloud/login",
            "/api/v1/cloud/verify",
            "/api/v1/cloud/token",
            "/api/v1/cloud/logout",
        }
    )
    if request.method not in {"GET", "HEAD", "OPTIONS"} and not (login or dashboard):
        return JSONResponse({"detail": "Read-only cloud preview"}, status_code=403)
    response = await call_next(request)
    if login and response.status_code == 200:
        preview.changed.set()
    return response
