"""The child inherits one private Unix socket. No filesystem mailbox or TCP."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager


@asynccontextmanager
async def status_stream(binary, *args, channels=None):
    if (args[0] == "--queue") != (channels is not None):
        raise ValueError("Queue worker requires a private command channel")
    channel = None
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    proc = writer = None
    try:
        with child:
            fd = child.fileno()
            proc = await asyncio.create_subprocess_exec(
                str(binary),
                str(fd),
                *args,
                pass_fds=(fd,),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        reader, writer = await asyncio.open_connection(sock=parent, limit=131072)

        if channels is not None:
            from .dispatch import PrintChannel

            channel = PrintChannel(writer)
            channels.append(channel)

        async def rows():
            while line := await asyncio.wait_for(reader.readline(), timeout=20):
                if not line.endswith(b"\n"):
                    raise ValueError("Truncated printer frame")
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("Invalid printer frame")
                if channel is None or not channel.receive(row):
                    yield row
            code = await asyncio.wait_for(proc.wait(), timeout=3)
            if code:
                raise RuntimeError(f"Status worker exited with code {code}")

        yield rows()
    finally:
        if channel is not None:
            channel.close()
        child.close()
        if writer is not None:
            writer.close()
        else:
            parent.close()
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3)
            except ProcessLookupError:
                await proc.wait()
            except TimeoutError:
                proc.kill()
                await proc.wait()
