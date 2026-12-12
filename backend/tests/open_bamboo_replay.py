"""Offline check: python -m backend.tests.open_bamboo_replay <frames.jsonl>."""

import json
import sys
from pathlib import Path

from backend.app.services.open_bamboo.client import CloudPrinterClient


def verify(path):
    frames = [json.loads(line) for line in Path(path).read_bytes().splitlines()]
    assert len(frames) == 7
    client = CloudPrinterClient(frames[0]["device_id"], "P1S")
    assert not client.ingest(dict(frames[0], device_id="other"))
    states = []
    for row in frames:
        assert client.ingest(row)
        assert not client.ingest(row)
        state = client.state
        assert state.connected and state.total_layers == 137
        states.append((state.state, state.layer_num, state.progress, state.remaining_time))
    assert states[0] == ("RUNNING", 12, 9, 118)
    assert states[4] == ("RUNNING", 57, 42, 96)
    assert states[5][0] == "PAUSE"
    assert states[-1] == ("FINISH", 137, 100, 0)
    assert state.raw_data["ams"][0]["tray"][0]["tray_type"] == "PLA"
    assert state.raw_data["vt_tray"][0]["id"] in (254, "254")
    assert not client.ingest(frames[0])
    assert not client.ingest(dict(frames[-1], age_ms=60000))
    assert not client.check_staleness()
    assert client.ingest(dict(frames[0], generation="g2"))
    assert not client.ingest(frames[-1])
    print("PASS", states)


if __name__ == "__main__":
    verify(sys.argv[1])
