"""Small, read-only projection shared by the isolated monitor and Bambuddy."""
import json
import math
import os
import time
from pathlib import Path

MAX_AGE = 15
STATES = {"idle", "printing", "preparing", "paused", "completed", "failed", "cancelled", "unknown", "busy"}


def number(value, low, high):
    if type(value) in (float, int) and low <= value <= high and math.isfinite(value):
        return value
    return None


def project(rows, ids, now):
    if len(rows) != len(ids) or {row["device_id"] for row in rows} != set(ids):
        raise ValueError("snapshot mismatch")
    result = {}
    for row in rows:
        age = number(row.get("status_age_ms"), 0, MAX_AGE * 1000)
        if age is None or row.get("online") is not True:
            continue
        job = row.get("job") or {}
        state = job.get("state", row.get("state"))
        temp = row.get("temperature") or {}
        result[row["device_id"]] = {
            "observed": now - age / 1000,
            "state": state if state in STATES else "unknown",
            "progress": number(job.get("progress_percent"), 0, 100),
            "nozzle": number(temp.get("nozzle_c"), -50, 600),
            "bed": number(temp.get("bed_c"), -50, 250),
        }
    return result


def read_status():
    path = os.getenv("BAMBUDDY_OBN_STATUS")
    if not path:
        return {}
    try:
        with Path(path).open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            return {}
        rows = json.loads(data)
        now = time.time()
        return {
            serial: {
                "state": row["state"],
                "age_ms": int((now - row["observed"]) * 1000),
                "progress": number(row.get("progress"), 0, 100),
                "nozzle": number(row.get("nozzle"), -50, 600),
                "bed": number(row.get("bed"), -50, 250),
            }
            for serial, row in rows.items()
            if row["state"] in STATES and 0 <= now - row["observed"] <= MAX_AGE
        }
    except (OSError, ValueError, AttributeError, KeyError, TypeError, OverflowError):
        return {}
