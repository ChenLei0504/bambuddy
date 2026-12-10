"""Single-process CN Open Bamboo monitor. No HTTP listener or command forwarding."""
import ctypes as c
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from threading import Event

from obn_status import project

STOP = Event()
OUTPUT = Path("/status/printers.json")
SESSION = Path("/session")
READ_OPS = {"capabilities", "client.open", "client.close", "devices.list", "watch.set", "snapshot.get"}


def publish(rows):
    temp = OUTPUT.with_suffix(".tmp")
    temp.write_text(json.dumps(rows, allow_nan=False), encoding="utf8")
    temp.replace(OUTPUT)


class Native:
    def __init__(self):
        lib = c.CDLL("./libbambu_networking.so", mode=c.RTLD_GLOBAL)
        self.call = lib.obn_queue_call_v1
        self.call.argtypes = [c.c_char_p, c.c_uint32, c.POINTER(c.c_void_p), c.POINTER(c.c_uint32)]
        self.call.restype = c.c_int32
        self.free = lib.obn_queue_free_v1
        self.free.argtypes = [c.c_void_p]
        self.free.restype = None
        self.connect = lib.bambu_network_connect_server
        self.connect.argtypes = [c.c_void_p]
        self.connected = lib.bambu_network_is_server_connected
        self.connected.argtypes = [c.c_void_p]
        self.connected.restype = c.c_bool
        self.shim = c.CDLL("./agent.so")
        self.shim.initialize_agent.argtypes = [c.c_char_p, c.POINTER(c.c_void_p)]
        self.shim.close_agent.argtypes = [c.c_void_p]
        self.shim.refresh_inventory.argtypes = [c.c_void_p, c.POINTER(c.c_uint)]
        self.agent = c.c_void_p()
        self.identity = None
        self.client = None

    def query(self, op, **params):
        if op not in READ_OPS:
            raise ValueError("unsupported operation")
        request = dict(api=1, request_id=uuid.uuid4().hex, op=op)
        if op not in ("capabilities", "client.open"):
            request.update(client_id=self.client, session_epoch=self.identity[1])
        if params:
            request["params"] = params
        raw = json.dumps(request).encode()
        ptr, size = c.c_void_p(), c.c_uint32()
        try:
            if self.call(raw, len(raw), c.byref(ptr), c.byref(size)) or not ptr.value or not 0 < size.value <= 2097152:
                raise RuntimeError("native transport")
            reply = json.loads(c.string_at(ptr, size.value))
        finally:
            if ptr.value:
                self.free(ptr)
        if reply.get("ok") is not True or any(reply.get(k) != request[k] for k in ("api", "request_id", "op")):
            raise RuntimeError("native response")
        identity = tuple(reply[k] for k in ("instance_id", "session_epoch", "capabilities_revision"))
        if not all(isinstance(v, str) and v for v in identity) or self.identity not in (None, identity):
            raise RuntimeError("session changed")
        self.identity = identity
        return reply["result"]

    def inventory(self):
        status = c.c_uint()
        if self.shim.refresh_inventory(self.agent, c.byref(status)) or status.value != 200:
            raise RuntimeError("inventory")
        devices = self.query("devices.list")["devices"]
        ids = sorted(row["device_id"] for row in devices)
        if len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("invalid inventory")
        if ids and self.query("watch.set", device_ids=ids)["device_ids"] != ids:
            raise RuntimeError("watch mismatch")
        return ids

    def run(self, log):
        if self.shim.initialize_agent(os.fsencode(SESSION), c.byref(self.agent)) or not self.agent.value:
            raise RuntimeError("initialization")
        caps = self.query("capabilities")
        if caps["session_state"] != "ready" or not READ_OPS.issubset(caps["operations"]):
            log("Session unavailable. Check the private CN session copy.")
            raise RuntimeError("session")
        if self.connect(self.agent):
            raise RuntimeError("cloud connect")
        self.client = self.query("client.open", name="Bambuddy monitor", lease_seconds=120)["client_id"]
        refresh_at = 0
        last_connected = time.monotonic()
        ids = []
        previous = None
        while not STOP.is_set():
            if time.monotonic() >= refresh_at:
                ids = self.inventory()
                refresh_at = time.monotonic() + 60
            online = self.connected(self.agent)
            rows = {}
            if online:
                last_connected = time.monotonic()
                if ids:
                    now = time.time()
                    snapshot = self.query("snapshot.get", device_ids=ids)
                    rows = project(snapshot["printers"], ids, now)
            elif time.monotonic() - last_connected > 90:
                raise RuntimeError("cloud timeout")
            publish(rows)
            current = (online, len(ids), len(rows))
            if current != previous:
                log(f"mqtt={online} bound={len(ids)} fresh={len(rows)}")
                previous = current
            STOP.wait(3)

    def close(self):
        try:
            if self.client:
                self.query("client.close")
        finally:
            if self.agent.value:
                self.shim.close_agent(self.agent)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--check-library"]:
        Native()
        sys.exit(0)
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    publish({})
    if SESSION.stat().st_uid != os.getuid() or SESSION.stat().st_mode & 0o077:
        sys.exit("Private session directory must be owned by uid 1000 with mode 0700")
    with os.fdopen(os.dup(1), "w", buffering=1) as output, open(os.devnull, "w") as null:
        os.dup2(null.fileno(), 1)
        os.dup2(null.fileno(), 2)
        try:
            native = Native()
            try:
                native.run(lambda message: print(message, file=output))
            finally:
                publish({})
                native.close()
        except Exception as exc:
            reason = str(exc) if type(exc) is RuntimeError else type(exc).__name__
            print(f"Monitor stopped ({reason}). No commands sent.", file=output)
            STOP.wait(15)
            sys.exit(1)
