"""Offline checks, no library, credentials, or printer required."""
import ctypes as c
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend/app/services"))
import monitor
from obn_status import project, read_status


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(device_id="a", online=True, status_age_ms=5000, state="busy",
                        temperature={"nozzle_c": 215, "bed_c": 60},
                        job={"state": "printing", "progress_percent": 0, "task_tag": "secret"})

    def test_multiple_printers_and_no_sensitive_fields(self):
        rows = [self.row, dict(self.row, device_id="b", online=False)]
        result = project(rows, ["b", "a"], 100)
        self.assertEqual(result, {"a": dict(observed=95, state="printing", progress=0, nozzle=215, bed=60)})

    def test_stale_unknown_or_invalid_frames(self):
        for age in [None, True, -1, 15001, float("nan")]:
            self.assertEqual(project([dict(self.row, status_age_ms=age)], ["a"], 100), {})

    def test_mismatched_device(self):
        with self.assertRaises(ValueError):
            project([self.row], ["b"], 100)

    def test_stale_and_future_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "printers.json"
            with patch.object(monitor, "OUTPUT", target), patch.dict(os.environ, BAMBUDDY_OBN_STATUS=str(target)):
                self.assertEqual(read_status(), {})
                monitor.publish(project([self.row], ["a"], 100))
                with patch("time.time", return_value=101):
                    self.assertEqual(read_status()["a"]["age_ms"], 6000)
                for now in [94, 111]:
                    with patch("time.time", return_value=now):
                        self.assertEqual(read_status(), {})
                target.write_bytes(b"{")
                self.assertEqual(read_status(), {})

    def test_read_only(self):
        native = monitor.Native.__new__(monitor.Native)
        for op in ("command.submit", "command.get", "job.get", "unknown"):
            with self.assertRaises(ValueError):
                native.query(op)

    def test_native_identity_change_and_free(self):
        client = monitor.Native.__new__(monitor.Native)
        client.identity = None
        freed = []
        def call(raw, length, out, size):
            req = json.loads(raw)
            reply = dict(req, ok=True, instance_id="instance", session_epoch=str(len(freed)),
                         capabilities_revision="1", result={"session_state": "ready"})
            buf = c.create_string_buffer(json.dumps(reply).encode())
            client.buf = buf
            out._obj.value = c.addressof(buf)
            size._obj.value = len(buf.value)
            return 0
        client.call = call
        client.free = freed.append
        self.assertEqual(client.query("capabilities")["session_state"], "ready")
        with self.assertRaises(RuntimeError):
            client.query("capabilities")
        self.assertEqual(len(freed), 2)

    def test_watch_snapshot_and_shutdown(self):
        client = monitor.Native.__new__(monitor.Native)
        client.agent = c.c_void_p(1)
        client.connect = lambda _: 0
        client.connected = lambda _: True
        class Shim:
            def initialize_agent(self, *args):
                return 0

            def refresh_inventory(self, agent, status):
                status._obj.value = 200
                return 0

            def close_agent(self, agent):
                pass
        client.shim = Shim()
        calls = []
        def query(op, **params):
            calls.append(op)
            return {"capabilities": {"session_state": "ready", "operations": list(monitor.READ_OPS)},
                    "client.open": {"client_id": "client"}, "devices.list": {"devices": [{"device_id": "a"}]},
                    "watch.set": {"device_ids": ["a"]}, "snapshot.get": {"printers": [self.row]},
                    "client.close": {}}[op]
        client.query = query
        with patch.object(monitor, "STOP") as stop, patch.object(monitor, "publish") as publish:
            stop.is_set.side_effect = [False, True]
            client.run(lambda _: None)
            client.close()
            self.assertEqual(publish.call_args.args[0]["a"]["progress"], 0)
        self.assertEqual(calls, ["capabilities", "client.open", "devices.list", "watch.set", "snapshot.get", "client.close"])


if __name__ == "__main__":
    unittest.main()
