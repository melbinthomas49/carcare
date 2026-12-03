"""ELM327 driver. Talks the ELM327 text protocol over any "transport":

* SerialTransport  – classic Bluetooth scanner paired with the Mac (/dev/cu.OBDII …)
* RelayTransport   – BLE scanner: Chrome holds the Bluetooth link and relays each
                     command/reply through the dashboard's websocket
* SimTransport     – the built-in simulated car (simulator.py)
"""
from __future__ import annotations

import asyncio
import glob
import itertools
import re
import time

import dtc
import pids


class ObdError(Exception):
    pass


# ---------------------------------------------------------------- transports
class SerialTransport:
    def __init__(self, port: str, baud: int = 38400):
        import serial  # pyserial
        self.label = port
        try:
            self._s = serial.Serial(port, baud, timeout=0.1, write_timeout=2)
        except Exception as e:  # noqa: BLE001
            raise ObdError(f"Couldn't open {port}: {e}. Is the scanner paired, plugged in and "
                           f"not connected to another app?") from e

    def _xfer(self, cmd: str, timeout: float) -> str:
        self._s.reset_input_buffer()
        self._s.write((cmd + "\r").encode("ascii"))
        buf, end = b"", time.monotonic() + timeout
        while time.monotonic() < end:
            chunk = self._s.read(256)
            if chunk:
                buf += chunk
                if b">" in buf:
                    break
        else:
            raise ObdError(f"Scanner didn't answer '{cmd}' within {timeout:.0f}s")
        return buf.decode("ascii", "replace").split(">")[0]

    async def send(self, cmd: str, timeout: float = 5.0) -> str:
        return await asyncio.to_thread(self._xfer, cmd, timeout)

    async def close(self):
        await asyncio.to_thread(self._s.close)


class RelayTransport:
    """Commands go to the browser (which owns the BLE link); replies come back via resolve()."""

    def __init__(self, push):
        self.label = "Bluetooth (BLE) via Chrome"
        self._push = push            # async fn(dict) -> sends to the browser
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future] = {}

    async def send(self, cmd: str, timeout: float = 5.0) -> str:
        rid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._waiting[rid] = fut
        try:
            await self._push({"type": "relay_cmd", "id": rid, "cmd": cmd, "timeout": timeout})
            return await asyncio.wait_for(fut, timeout + 1)
        except asyncio.TimeoutError:
            raise ObdError(f"Scanner didn't answer '{cmd}' (BLE relay timeout)") from None
        finally:
            self._waiting.pop(rid, None)

    def resolve(self, rid: int, text: str = "", error: str = ""):
        fut = self._waiting.get(rid)
        if fut and not fut.done():
            if error:
                fut.set_exception(ObdError(error))
            else:
                fut.set_result(text)

    async def close(self):
        for fut in self._waiting.values():
            if not fut.done():
                fut.set_exception(ObdError("Bluetooth disconnected"))


class SimTransport:
    def __init__(self, emulator):
        self.label = "Simulated car"
        self.emu = emulator

    async def send(self, cmd: str, timeout: float = 5.0) -> str:
        await asyncio.sleep(0.02)        # a real ELM327 takes ~20–60 ms per request
        return self.emu.handle(cmd)

    async def close(self):
        pass


def list_serial_ports() -> list[dict]:
    """Serial ports that might be the scanner (macOS names them /dev/cu.<device name>)."""
    ports = []
    try:
        from serial.tools import list_ports
        found = [p.device for p in list_ports.comports()]
    except Exception:  # noqa: BLE001
        found = []
    found += glob.glob("/dev/cu.*") + glob.glob("/dev/rfcomm*")
    for dev in sorted(set(found)):
        if any(s in dev for s in ("Bluetooth-Incoming-Port", "debug-console", "wlan-debug")):
            continue
        likely = bool(re.search(r"obd|elm|v-?link|car|scan|vgate|veepeak", dev, re.I))
        ports.append({"device": dev, "likely": likely})
    ports.sort(key=lambda p: not p["likely"])
    return ports


# ---------------------------------------------------------------- protocol
def _lines(raw: str) -> list[str]:
    out = []
    for line in re.split(r"[\r\n]+", raw):
        line = line.strip()
        if line and not line.upper().startswith("SEARCHING"):
            out.append(line)
    return out


_ERRORS = ("UNABLE TO CONNECT", "BUS INIT", "CAN ERROR", "BUS ERROR", "FB ERROR",
           "DATA ERROR", "STOPPED", "ERR")


class ELM327:
    def __init__(self, transport):
        self.t = transport
        self.lock = asyncio.Lock()
        self.info: dict = {}
        self.supported: list[str] = []   # reading keys this car answers
        self.is_can = True

    async def cmd(self, c: str, timeout: float = 5.0) -> str:
        async with self.lock:
            return await self.t.send(c, timeout)

    async def initialize(self, log=lambda m: None) -> dict:
        log("Resetting scanner (ATZ)…")
        ver = await self.cmd("ATZ", timeout=6)
        version = next((l for l in _lines(ver) if "ELM" in l.upper()), "unknown")
        for c in ("ATE0", "ATL0", "ATS0", "ATH0", "ATAT1", "ATSP0"):
            await self.cmd(c)
        log(f"Scanner says: {version}. Searching for the car's protocol (can take ~10 s)…")
        raw = await self.cmd("0100", timeout=20)
        up = raw.upper()
        if "UNABLE TO CONNECT" in up or "NO DATA" in up or "41" not in up.replace(" ", ""):
            raise ObdError("The scanner is on but the car didn't answer. Turn the ignition ON "
                           "(or start the engine), then try again.")
        supported_nums = set()
        base, reply = 0x00, raw
        while True:
            # Automatic cars often get a reply from the gearbox ECU as well as the engine
            # ECU, in either order; a PID counts as supported if any ECU reports it.
            replies = self._mode01_all(reply, f"{base:02X}", 4)
            if not replies:
                break
            nums = set()
            for data in replies:
                nums |= pids.supported_from_bitmask(base, data)
            supported_nums |= nums
            nxt = base + 0x20
            if nxt not in nums or nxt > 0xA0:
                break
            base, reply = nxt, await self.cmd(f"01{nxt:02X}")
        proto = _lines(await self.cmd("ATDPN"))
        pnum = proto[0].upper().lstrip("A") if proto else "?"
        self.is_can = pnum in ("6", "7", "8", "9", "A", "B", "C")
        desc = _lines(await self.cmd("ATDP"))
        self.supported = [r.key for r in pids.READINGS
                          if r.pid is None or int(r.pid, 16) in supported_nums]
        self.info = {"elm_version": version, "protocol": desc[0] if desc else pnum,
                     "is_can": self.is_can, "supported": self.supported,
                     "supported_pids": sorted(f"{n:02X}" for n in supported_nums)}
        log(f"Connected: {self.info['protocol']}. {len(self.supported)} readings available.")
        return self.info

    @staticmethod
    def _mode01_all(raw: str, pid: str, n: int) -> list[list[int]]:
        """Data bytes of every ECU's answer to mode 01 `pid` (one list per answering ECU)."""
        want = "41" + pid.upper()
        out = []
        for line in _lines(raw):
            h = line.replace(" ", "").upper()
            if re.fullmatch(r"[0-9A-F]:.*", h):     # multi-frame index prefix
                h = h[2:]
            i = h.find(want)
            if i != -1 and re.fullmatch(r"[0-9A-F]+", h[i:]):
                body = h[i + len(want):]
                if len(body) >= 2 * n:
                    out.append([int(body[j:j + 2], 16) for j in range(0, 2 * n, 2)])
        return out

    @classmethod
    def _mode01_bytes(cls, raw: str, pid: str, n: int):
        found = cls._mode01_all(raw, pid, n)
        return found[0] if found else None

    async def read(self, key: str):
        r = pids.BY_KEY[key]
        if r.pid is None:                                  # battery via ATRV
            m = re.search(r"(\d+(?:\.\d+)?)\s*V", await self.cmd("ATRV"), re.I)
            return float(m.group(1)) if m else None
        raw = await self.cmd("01" + r.pid)
        if any(e in raw.upper() for e in _ERRORS):
            return None
        data = self._mode01_bytes(raw, r.pid, r.nbytes)
        return r.decode(data) if data else None

    async def mil_status(self) -> dict:
        replies = self._mode01_all(await self.cmd("0101"), "01", 1)
        if not replies:
            return {"mil_on": None, "count": None}
        # Light is on if any ECU says so; stored-code counts add up across ECUs.
        return {"mil_on": any(d[0] & 0x80 for d in replies),
                "count": sum(d[0] & 0x7F for d in replies)}

    async def read_dtcs(self) -> dict:
        out = {}
        for kind, (mode, _, _) in dtc.KINDS.items():
            raw = await self.cmd(mode, timeout=8)
            if "?" in raw:          # very old ELM clones don't know mode 0A
                out[kind] = None
                continue
            out[kind] = dtc.parse(raw, kind, self.is_can)
        out.update(await self.mil_status())
        return out

    async def clear_dtcs(self) -> bool:
        raw = await self.cmd("04", timeout=8)
        return "44" in raw.replace(" ", "")

    async def close(self):
        await self.t.close()
