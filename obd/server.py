#!/usr/bin/env python3
"""CarCare+ live OBD dashboard — local server.

    python3 server.py                 # then open http://127.0.0.1:8000 in Chrome
    python3 server.py --sim           # start with the simulated car already connected
    python3 server.py --serial /dev/cu.OBDII   # auto-connect a classic-Bluetooth scanner
    python3 server.py --list-ports    # show serial ports that might be the scanner
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import logging
import os
import sys
import time

from aiohttp import WSMsgType, web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db                     # noqa: E402
import dtc                    # noqa: E402
import pids                   # noqa: E402
from elm327 import (ELM327, ObdError, RelayTransport, SerialTransport,  # noqa: E402
                    SimTransport, list_serial_ports)
from simulator import Elm327Emulator  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("obd")

MIN_CYCLE = 0.25          # seconds per polling cycle at most 4 Hz for fast readings
MIL_EVERY = 30            # seconds between check-engine-light checks


class Session:
    """Owns the one scanner connection and fans data out to every open dashboard tab."""

    def __init__(self, con):
        self.con = con
        self.clients: set[web.WebSocketResponse] = set()
        self.relay_ws = None
        self.elm: ELM327 | None = None
        self.task: asyncio.Task | None = None
        self.state = "disconnected"
        self.mode = None
        self.latest: dict = {}
        self.recorder: db.TripRecorder | None = None
        self.last_dtcs = None
        self.history = collections.deque()   # recent readings, replayed to newly opened tabs

    # -- fan-out
    async def send(self, ws, msg):
        try:
            await ws.send_json(msg)
        except Exception:  # noqa: BLE001
            self.clients.discard(ws)

    async def broadcast(self, msg):
        for ws in list(self.clients):
            await self.send(ws, msg)

    async def say(self, text, level="info"):
        log.info(text)
        await self.broadcast({"type": "log", "level": level, "text": text, "t": time.time()})

    async def set_state(self, state, detail=""):
        self.state = state
        await self.broadcast(self.status_msg(detail))

    def status_msg(self, detail=""):
        return {"type": "status", "state": self.state, "mode": self.mode, "detail": detail,
                "info": self.elm.info if self.elm else None}

    # -- connect / disconnect
    async def connect(self, mode, port=None, ws=None):
        if self.state in ("connecting", "connected"):
            await self.disconnect("Switching connection")
        self.mode = mode
        await self.set_state("connecting")
        try:
            if mode == "sim":
                transport = SimTransport(Elm327Emulator())
            elif mode == "serial":
                if not port:
                    ports = list_serial_ports()
                    if not ports:
                        raise ObdError("No serial port found. Pair the scanner in System Settings → "
                                       "Bluetooth first (PIN 1234 or 0000).")
                    port = ports[0]["device"]
                await self.say(f"Opening {port}…")
                transport = await asyncio.to_thread(SerialTransport, port)
            elif mode == "ble":
                if ws is None:
                    raise ObdError("BLE needs the Chrome tab that holds the Bluetooth link")
                self.relay_ws = ws
                transport = RelayTransport(lambda m: self.send(ws, m))
            else:
                raise ObdError(f"Unknown mode {mode}")
            self.elm = ELM327(transport)
            info = await self.elm.initialize(log=lambda m: asyncio.ensure_future(self.say(m)))
            info["source"] = transport.label
            db.set_car_info(self.con, {"last_connection": info, "last_connected_at": time.time()})
            self.recorder = db.TripRecorder(self.con, source=transport.label,
                                            protocol=info.get("protocol", ""))
            await self.set_state("connected")
            self.task = asyncio.create_task(self.poll())
            asyncio.create_task(self.read_dtcs())
        except Exception as e:  # noqa: BLE001
            log.exception("connect failed")
            await self.say(str(e), "error")
            await self._teardown()
            await self.set_state("disconnected", str(e))

    async def _teardown(self):
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
            try:
                await self.task
            except BaseException:  # noqa: BLE001
                pass
        self.task = None
        if self.recorder:
            self.recorder.finish()
            self.recorder = None
        if self.elm:
            try:
                await self.elm.close()
            except Exception:  # noqa: BLE001
                pass
        self.elm = None
        self.relay_ws = None
        self.latest = {}
        self.history.clear()

    async def disconnect(self, why="Disconnected"):
        await self._teardown()
        await self.set_state("disconnected", why)

    # -- polling
    async def poll(self):
        elm = self.elm
        fast = [k for k in elm.supported if pids.BY_KEY[k].fast]
        slow = [k for k in elm.supported if not pids.BY_KEY[k].fast]
        slow_i, failures, quiet_since, last_mil = 0, 0, None, 0.0
        while True:
            t0 = time.monotonic()
            keys = fast + ([slow[slow_i % len(slow)]] if slow else [])
            slow_i += 1
            try:
                for k in keys:
                    v = await elm.read(k)
                    self.latest[k] = v
                if time.monotonic() - last_mil > MIL_EVERY:
                    last_mil = time.monotonic()
                    mil = await elm.mil_status()
                    await self.broadcast({"type": "mil", **mil})
                failures = 0
            except ObdError as e:
                failures += 1
                await self.say(f"{e}", "warning")
                if failures >= 3:
                    await self.say("Lost contact with the scanner. Unplug it, check the ignition is ON, "
                                   "plug it back in and press Connect.", "error")
                    asyncio.create_task(self.disconnect("Scanner stopped answering"))
                    return
                continue
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("poll error")
                await self.say(f"Unexpected error: {e}", "error")
                asyncio.create_task(self.disconnect(str(e)))
                return

            fast_vals = [self.latest.get(k) for k in fast]
            if fast and all(v is None for v in fast_vals):
                quiet_since = quiet_since or time.monotonic()
                if time.monotonic() - quiet_since > 10:
                    await self.broadcast({"type": "engine", "answering": False})
            else:
                quiet_since = None
            trip_id = self.recorder.update(dict(self.latest)) if self.recorder else None
            status = {k: pids.status(pids.BY_KEY[k], v) for k, v in self.latest.items()
                      if v is not None and pids.BY_KEY[k].warn}
            msg = {"type": "readings", "t": time.time(), "values": dict(self.latest),
                   "status": status, "trip": self.recorder.summary() if trip_id else None}
            self.history.append(msg)
            while self.history and self.history[0]["t"] < msg["t"] - 120:
                self.history.popleft()
            await self.broadcast(msg)
            await asyncio.sleep(max(0.0, MIN_CYCLE - (time.monotonic() - t0)))

    # -- fault codes
    async def read_dtcs(self):
        if not self.elm:
            return
        try:
            res = await self.elm.read_dtcs()
        except ObdError as e:
            await self.say(f"Couldn't read fault codes: {e}", "warning")
            return
        db.save_dtc_scan(self.con, res, self.recorder.trip_id if self.recorder else None)
        self.last_dtcs = self.dtc_msg(res)
        await self.broadcast(self.last_dtcs)

    @staticmethod
    def dtc_msg(res):
        lists = {}
        for kind in dtc.KINDS:
            codes = res.get(kind)
            lists[kind] = None if codes is None else [dtc.explain(c) for c in codes]
        return {"type": "dtcs", "t": time.time(), "mil_on": res.get("mil_on"),
                "count": res.get("count"), "kinds": {k: v[2] for k, v in dtc.KINDS.items()}, **lists}

    async def clear_dtcs(self, confirm):
        if confirm != "CLEAR":
            await self.say("Fault codes were NOT cleared (no confirmation).", "warning")
            return
        if not self.elm:
            return
        codes = (self.last_dtcs or {}).get("stored") or []
        ok = await self.elm.clear_dtcs()
        db.save_dtc_clear(self.con, [c["code"] for c in codes])
        await self.say("Fault codes cleared. If the fault is still there, they will come back."
                       if ok else "The car did not confirm clearing the codes.",
                       "info" if ok else "warning")
        await self.read_dtcs()


# ---------------------------------------------------------------- HTTP / websocket
SESSION = web.AppKey("session", Session)


async def ws_handler(request):
    sess: Session = request.app[SESSION]
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    sess.clients.add(ws)
    await sess.send(ws, sess.status_msg())
    if sess.state == "connected":
        for past in list(sess.history):
            await sess.send(ws, past)
        if sess.last_dtcs:
            await sess.send(ws, sess.last_dtcs)
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            m = json.loads(msg.data)
            t = m.get("type")
            if t == "connect":
                asyncio.create_task(sess.connect(m.get("mode"), m.get("port"), ws))
            elif t == "disconnect":
                await sess.disconnect("Disconnected by you")
            elif t == "relay_resp" and sess.elm and isinstance(sess.elm.t, RelayTransport):
                sess.elm.t.resolve(m.get("id"), m.get("text", ""), m.get("error", ""))
            elif t == "ble_lost" and sess.mode == "ble":
                await sess.disconnect("Bluetooth link lost")
            elif t == "read_dtcs":
                asyncio.create_task(sess.read_dtcs())
            elif t == "clear_dtcs":
                asyncio.create_task(sess.clear_dtcs(m.get("confirm")))
            elif t == "geo" and sess.recorder:
                sess.recorder.set_position(m.get("lat"), m.get("lon"))
    finally:
        sess.clients.discard(ws)
        if ws is sess.relay_ws:
            await sess.disconnect("The Chrome tab holding the Bluetooth link was closed")
    return ws


async def api_meta(request):
    return web.json_response([{"key": r.key, "name": r.name, "unit": r.unit, "normal": r.normal,
                               "lo": r.lo, "hi": r.hi, "digits": r.digits, "fast": r.fast}
                              for r in pids.READINGS])


async def api_ports(request):
    return web.json_response(await asyncio.to_thread(list_serial_ports))


async def api_trips(request):
    con = request.app[SESSION].con
    rows = con.execute("SELECT * FROM trips ORDER BY id DESC LIMIT 50").fetchall()
    return web.json_response([dict(r) for r in rows])


async def api_export(request):
    """All trips, their once-a-second snapshots and fault-code scans as one JSON file,
    for opening in the CarCare+ artifact dashboard. Locations are left out."""
    con = request.app[SESSION].con
    trips = []
    for t in con.execute("SELECT * FROM trips ORDER BY id").fetchall():
        snaps = [[round(r["ts"], 2), json.loads(r["data"]), r["idle"]] for r in con.execute(
            "SELECT ts, data, idle FROM snapshots WHERE trip_id=? ORDER BY ts", (t["id"],))]
        trips.append({**dict(t), "snapshots": snaps})
    scans = []
    for s in con.execute("SELECT * FROM dtc_scans ORDER BY ts").fetchall():
        scan = {"ts": s["ts"], "trip_id": s["trip_id"],
                "mil_on": None if s["mil_on"] is None else bool(s["mil_on"])}
        for kind in dtc.KINDS:
            codes = json.loads(s[kind]) if s[kind] else None
            scan[kind] = None if codes is None else [dtc.explain(c) for c in codes]
        scans.append(scan)
    car = {r["key"]: json.loads(r["value"]) for r in con.execute("SELECT key, value FROM car")}
    body = {"format": "carcare-obd-export", "version": 1, "exported_at": time.time(),
            "car": car.get("last_connection", {}), "trips": trips, "dtc_scans": scans}
    name = time.strftime("carcare-trips-%Y%m%d-%H%M.json")
    return web.json_response(body, headers={"Content-Disposition": f'attachment; filename="{name}"'})


async def index(request):
    return web.FileResponse(os.path.join(HERE, "static", "index.html"),
                            headers={"Cache-Control": "no-store"})


def make_app(db_path=db.DEFAULT_DB):
    app = web.Application()
    app[SESSION] = Session(db.connect(db_path))
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/meta", api_meta)
    app.router.add_get("/api/ports", api_ports)
    app.router.add_get("/api/trips", api_trips)
    app.router.add_get("/api/export", api_export)
    app.router.add_static("/static/", os.path.join(HERE, "static"))

    async def on_shutdown(app):
        await app[SESSION].disconnect("Server stopped")
    app.on_shutdown.append(on_shutdown)
    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--db", default=db.DEFAULT_DB, help="SQLite file for trips (default: obd/car.db)")
    ap.add_argument("--sim", action="store_true", help="connect the simulated car on start")
    ap.add_argument("--serial", metavar="PORT", help="connect this serial port on start, e.g. /dev/cu.OBDII")
    ap.add_argument("--list-ports", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if a.list_ports:
        ports = list_serial_ports()
        for p in ports:
            print(("★ " if p["likely"] else "  ") + p["device"])
        if not ports:
            print("No serial ports. Pair the scanner in System Settings → Bluetooth first.")
        return
    app = make_app(a.db)
    if a.sim or a.serial:
        async def autoconnect(app):
            asyncio.create_task(app[SESSION].connect("sim" if a.sim else "serial", a.serial))
        app.on_startup.append(autoconnect)
    print(f"\n  CarCare+ OBD dashboard → http://{a.host}:{a.port}  (open it in Google Chrome)\n"
          f"  Trips are saved to {a.db}\n  Press Ctrl+C to stop.\n")
    web.run_app(app, host=a.host, port=a.port, print=None)


if __name__ == "__main__":
    main()
