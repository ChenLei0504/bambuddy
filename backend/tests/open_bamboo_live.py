"""Read-only ARM64 smoke check. Never load the scheduler or database."""

import asyncio
import sys

from backend.app.core import database  # noqa: F401 - initialize ORM before importing printer models
from backend.app.services.open_bamboo.runtime import cloud_inventory
from backend.app.services.printer_manager import PrinterManager


async def main(binary, session):
    manager = PrinterManager()
    async with cloud_inventory(manager, binary, session) as (devices, task):
        print("inventory", len(devices), flush=True)
        for attempt in range(12):
            if (await asyncio.wait({task}, timeout=5))[0]:
                await task
            statuses = manager.get_all_statuses()
            online = sum(s.connected for s in statuses.values())
            print("fresh", online, "of", len(devices), flush=True)
            if (attempt >= 2 and online == len(devices)) or attempt == 11:
                for pid, state in statuses.items():
                    print(
                        devices[pid].serial_number[-4:],
                        state.connected,
                        state.state,
                        state.progress,
                        state.layer_num,
                        state.total_layers,
                        "ams",
                        len(state.raw_data.get("ams") or []),
                        "external",
                        bool(state.raw_data.get("vt_tray")),
                        "temps",
                        bool(state.temperatures),
                        flush=True,
                    )
                if not online:
                    raise RuntimeError("No fresh devices")
                break
    assert not manager.get_all_statuses()
    print("closed")


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
