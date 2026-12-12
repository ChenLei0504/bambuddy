"""Linux integration test with the compiled read-only worker."""

import asyncio
import json
import sys
from pathlib import Path

from backend.app.services.open_bamboo.transport import status_stream


async def verify(binary, fixtures):
    if Path(fixtures).is_dir():
        files = sorted(Path(fixtures).glob("*.json"))
        async with status_stream(binary, "--fixtures", *map(str, files)) as rows:
            received = [row async for row in rows]
        assert len(received) == 7
        assert all("wifi_signal" not in row["print"] for row in received)
        assert "gcode_state" not in received[1]["print"]
        for row in received:
            print(json.dumps(row))
        return
    expected = [json.loads(line) for line in Path(fixtures).read_bytes().splitlines()]
    async with status_stream(binary, "--replay", fixtures) as rows:
        received = [row async for row in rows]
    assert len(received) == 7 and expected == received
    try:
        async with status_stream(binary, "--replay", fixtures + ".missing") as rows:
            await anext(rows)
    except RuntimeError as exc:
        assert "code 3" in str(exc)
    else:
        raise AssertionError("worker failure went unnoticed")
    for row in received:
        print(json.dumps(row))


if __name__ == "__main__":
    asyncio.run(verify(*sys.argv[1:]))
