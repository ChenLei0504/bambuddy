import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.app.services.open_bamboo import client as cloud
from backend.app.services.printer_manager import PrinterManager


def sample(serial="A", frame="1"):
    return {
        "device_id": serial,
        "generation": "g1",
        "frame": frame,
        "age_ms": 0,
        "online": True,
        "print": {"command": "push_status", "gcode_state": "RUNNING", "mc_percent": 27},
    }


def test_isolated_observers():
    mgr = PrinterManager()
    printer = SimpleNamespace(id=1, serial_number="A", name="test", model="A1")
    second = SimpleNamespace(id=2, serial_number="B", name="second", model="P1S")
    with mgr.observe_cloud(printer) as a, mgr.observe_cloud(second) as b:
        assert not mgr.is_connected(1)
        assert mgr.get_client(1) is a
        assert not a.start_print("not-sent")
        assert not a.stop_print()
        assert not a.ingest(sample("B"))
        assert a.ingest(sample())
        assert mgr.is_connected(1) and not mgr.is_connected(2)
        assert mgr.get_status(1).state == "RUNNING"
        assert mgr.get_all_statuses()[1].progress == 27
        assert mgr.get_status(2) is b.state
        with pytest.raises(ValueError), mgr.observe_cloud(printer):
            pass
    assert not mgr.get_all_statuses()
    assert not a.state.connected


def test_duplicate_never_renews():
    a = cloud.CloudPrinterClient("A", "A1")
    with patch.object(cloud, "time") as clock:
        clock.monotonic.return_value = 100
        assert a.ingest(sample())
        clock.monotonic.return_value = 145
        assert not a.ingest(sample())
        assert a.check_staleness()
        clock.monotonic.return_value = 161
        assert not a.check_staleness()
        assert not a.ingest(sample())
        assert a.ingest(sample(frame="2"))


def test_worker_exit():
    seen = []
    a = cloud.CloudPrinterClient("A", "A1", lambda s: seen.append(s.connected))

    @asynccontextmanager
    async def stream(*args):
        async def rows():
            yield sample()
            raise RuntimeError("worker exited")

        yield rows()

    with patch.object(cloud, "status_stream", stream), pytest.raises(RuntimeError, match="worker exited"):
        asyncio.run(cloud.observe("test", ".", {"A": a}))
    assert seen == [True, False]


def test_one_worker_per_inventory():
    mgr = PrinterManager()
    printers = [SimpleNamespace(id=i, serial_number=str(i), name="test", model="A1") for i in range(1, 6)]

    @asynccontextmanager
    async def stream(*args):
        assert args == ("worker", "--session", "config", "1", "2", "3", "4", "5")

        async def rows():
            for i in range(1, 6):
                yield sample(str(i))
            assert all(mgr.is_connected(i) for i in range(1, 6))
            assert len(mgr.get_all_statuses()) == 5
            raise RuntimeError("shutdown")

        yield rows()

    with patch.object(cloud, "status_stream", stream), pytest.raises(RuntimeError, match="shutdown"):
        asyncio.run(mgr.monitor_cloud("worker", "config", printers))
    assert not mgr.get_all_statuses()
    with pytest.raises(ValueError, match="distinct"):
        asyncio.run(mgr.monitor_cloud("worker", "config", printers + printers))
    assert not mgr.get_all_statuses()


def test_native_callbacks_and_dispatch_gate():
    from unittest.mock import AsyncMock

    from backend.app.services.print_scheduler import PrintScheduler

    async def run():
        manager = PrinterManager()
        manager.set_event_loop(asyncio.get_running_loop())
        changed = []

        async def record(pid, state):
            changed.append((pid, state.state))

        manager.set_status_change_callback(record)
        printer = SimpleNamespace(id=3, serial_number="A", name="test", model="A1", ip_address="cloud.invalid")
        with manager.observe_cloud(printer) as client:
            assert not await manager.connect_printer(printer)
            for index, state in enumerate(("RUNNING", "PAUSE", "RUNNING", "FINISH"), 1):
                row = sample(frame=str(index))
                row["print"]["gcode_state"] = state
                assert client.ingest(row)
                assert not client.ingest(row)
                await asyncio.sleep(0.01)
            assert changed == [(3, name) for name in ("RUNNING", "PAUSE", "RUNNING", "FINISH")]
            assert not manager.supports_dispatch(3)
            with patch("backend.app.services.print_scheduler.printer_manager", manager):
                scheduler = PrintScheduler()
                assert not scheduler._is_printer_idle(3, require_plate_clear=False)
                db = AsyncMock()
                await scheduler._start_print(db, SimpleNamespace(id=11, printer_id=3))
                db.commit.assert_awaited_once()
                assert client._client is None
        assert not client.ingest(sample(frame="5"))
        assert manager.get_client(3) is None
        assert not manager.supports_dispatch(3)

    asyncio.run(run())


def test_lan_and_cloud_coexist():
    from unittest.mock import MagicMock

    manager = PrinterManager()
    lan = MagicMock()
    manager._clients[4] = lan
    printer = SimpleNamespace(id=5, serial_number="A", name="cloud", model="A1")
    with manager.observe_cloud(printer) as client:
        assert manager.get_client(4) is lan
        assert manager.supports_dispatch(4)
        assert manager.get_client(5) is client
        assert not manager.supports_dispatch(5)
        assert set(manager.get_all_statuses()) == {4, 5}
    lan.disconnect.assert_not_called()
    assert manager.get_client(4) is lan
