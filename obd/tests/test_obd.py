"""Run from the obd/ folder:  python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import db          # noqa: E402
import dtc         # noqa: E402
import pids        # noqa: E402
from elm327 import ELM327, RelayTransport, SimTransport  # noqa: E402
from simulator import Car, Elm327Emulator  # noqa: E402


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class TestPids(unittest.TestCase):
    def test_bitmask_roundtrip(self):
        nums = {0x04, 0x05, 0x0C, 0x0D, 0x20}
        self.assertEqual(pids.supported_from_bitmask(0, pids.bitmask_for(0, nums)), nums)

    def test_known_reply(self):
        # 0100 -> BE 3E B8 11 is a classic real-world reply
        got = pids.supported_from_bitmask(0, [0xBE, 0x3E, 0xB8, 0x11])
        for p in (0x01, 0x03, 0x04, 0x05, 0x0C, 0x0D, 0x0F, 0x11, 0x20):
            self.assertIn(p, got)

    def test_decoders(self):
        self.assertEqual(pids.BY_KEY["rpm"].decode([0x1A, 0xF8]), 1726)
        self.assertEqual(pids.BY_KEY["coolant"].decode([0x7B]), 83)
        self.assertAlmostEqual(pids.BY_KEY["module_voltage"].decode([0x37, 0x6E]), 14.19)
        self.assertEqual(pids.status(pids.BY_KEY["coolant"], 115), "critical")
        self.assertIsNone(pids.status(pids.BY_KEY["coolant"], 92))


class TestDtc(unittest.TestCase):
    def test_decode(self):
        self.assertEqual(dtc.decode_pair(0x01, 0x33), "P0133")
        self.assertEqual(dtc.decode_pair(0x41, 0x23), "C0123")
        self.assertEqual(dtc.decode_pair(0x81, 0x00), "B0100")
        self.assertEqual(dtc.decode_pair(0xC1, 0x00), "U0100")
        self.assertEqual(dtc.encode("P242F"), (0x24, 0x2F))

    def test_can_single_frame(self):
        self.assertEqual(dtc.parse("43 02 01 71 04 42\r\r", "stored", True), ["P0171", "P0442"])

    def test_can_no_codes(self):
        self.assertEqual(dtc.parse("4300\r", "stored", True), [])

    def test_can_multi_frame(self):
        raw = "00A\r0: 43 04 01 71 04 42\r1: 03 01 04 20 00 00 00\r\r"
        self.assertEqual(dtc.parse(raw, "stored", True), ["P0171", "P0442", "P0301", "P0420"])

    def test_non_can_multi_ecu(self):
        raw = "43 01 33 00 00 00 00\r43 03 01 00 00 00 00\r"
        self.assertEqual(dtc.parse(raw, "stored", False), ["P0133", "P0301"])

    def test_ignores_other_modes(self):
        self.assertEqual(dtc.parse("47 01 04 42\r", "stored", True), [])
        self.assertEqual(dtc.parse("47 01 04 42\r", "pending", True), ["P0442"])

    def test_explain(self):
        self.assertIn("misfire", dtc.explain("p0301")["title"].lower())
        self.assertEqual(dtc.explain("P1234")["generic"], False)
        self.assertEqual(dtc.explain("hello")["severity"], "unknown")


class TestElmWithSimulator(unittest.IsolatedAsyncioTestCase):
    async def test_session(self):
        emu = Elm327Emulator()
        elm = ELM327(SimTransport(emu))
        info = await elm.initialize()
        self.assertTrue(info["is_can"])
        self.assertIn("rpm", info["supported"])
        self.assertIn("battery", info["supported"])
        self.assertNotIn("oil_temp", info["supported"])     # sim car doesn't report 5C
        rpm = await elm.read("rpm")
        self.assertTrue(700 < rpm < 6000, rpm)
        self.assertTrue(10 < await elm.read("battery") < 16)
        self.assertIsNone(await elm.read("oil_temp"))       # NO DATA -> None
        codes = await elm.read_dtcs()
        self.assertEqual(codes["stored"], ["P0171"])
        self.assertEqual(codes["pending"], ["P0442"])
        self.assertTrue(codes["mil_on"])
        self.assertTrue(await elm.clear_dtcs())
        codes = await elm.read_dtcs()
        self.assertEqual(codes["stored"], [])
        self.assertEqual(codes["permanent"], ["P0171"])    # permanent survives a clear
        self.assertFalse(codes["mil_on"])

    async def test_ignition_off(self):
        car = Car()
        car.engine_on = False
        elm = ELM327(SimTransport(Elm327Emulator(car)))
        with self.assertRaisesRegex(Exception, "ignition"):
            await elm.initialize()

    async def test_many_codes_multiframe_end_to_end(self):
        car = Car()
        car.stored = ["P0171", "P0442", "P0301", "P0420", "U0100"]
        elm = ELM327(SimTransport(Elm327Emulator(car)))
        await elm.initialize()
        self.assertEqual((await elm.read_dtcs())["stored"], car.stored)

    async def test_gearbox_ecu_answers_first(self):
        """Automatic cars: the gearbox ECU also answers 0100/0101, sometimes before the engine."""
        class TwoEcus(SimTransport):
            TCM = {"0100": "41 00 80 08 00 00", "0101": "41 01 00 00 00 00"}

            async def send(self, cmd, timeout=5.0):
                reply = await super().send(cmd, timeout)
                return self.TCM[cmd] + "\r" + reply if cmd in self.TCM else reply

        elm = ELM327(TwoEcus(Elm327Emulator()))
        info = await elm.initialize()
        self.assertIn("rpm", info["supported"])            # from the engine ECU's bitmask
        self.assertIn("ambient_temp", info["supported"])   # 0146: needs the 0120/0140 chain
        mil = await elm.mil_status()
        self.assertTrue(mil["mil_on"])                     # engine says on, gearbox says off
        self.assertEqual(mil["count"], 1)

    async def test_ble_relay(self):
        """Commands go out through push(); a fake 'browser' answers from the emulator."""
        emu = Elm327Emulator()
        relay = None

        async def push(msg):
            async def answer():
                await asyncio.sleep(0.005)
                relay.resolve(msg["id"], emu.handle(msg["cmd"]))
            asyncio.ensure_future(answer())

        relay = RelayTransport(push)
        elm = ELM327(relay)
        info = await elm.initialize()
        self.assertIn("speed", info["supported"])
        self.assertIsNotNone(await elm.read("coolant"))


class TestTrips(unittest.TestCase):
    def test_jitter_is_not_harsh(self):
        con = db.connect(os.path.join(tempfile.mkdtemp(), "t.db"))
        clk = FakeClock()
        rec = db.TripRecorder(con, clock=clk)
        for i in range(200):                    # 4 Hz, steady 6 km/h/s accel + +-1.5 km/h jitter
            clk.t += 0.25
            rec.update({"rpm": 2000, "speed": 1.5 * i + (1.5 if i % 2 else -1.5)})
        rec.finish()
        t = dict(con.execute("SELECT * FROM trips").fetchone())
        self.assertEqual((t["harsh_accels"], t["harsh_brakes"]), (0, 0))

    def test_trip_lifecycle(self):
        con = db.connect(os.path.join(tempfile.mkdtemp(), "t.db"))
        clk = FakeClock()
        rec = db.TripRecorder(con, source="test", end_after=20, clock=clk)
        self.assertIsNone(rec.update({"rpm": 0, "speed": 0}))           # engine off: no trip
        for i in range(30):                                            # 30 s idling
            clk.t += 1
            rec.update({"rpm": 800, "speed": 0, "coolant": 80 + i * 0.1, "battery": 14.1})
        for _ in range(60):                                            # 60 s at 36 km/h
            clk.t += 1
            rec.update({"rpm": 1800, "speed": 36, "coolant": 90, "battery": 14.2})
        for _ in range(25):                                            # engine off 25 s
            clk.t += 1
            rec.update({"rpm": 0, "speed": 0})
        self.assertIsNone(rec.trip_id)
        t = dict(con.execute("SELECT * FROM trips").fetchone())
        self.assertAlmostEqual(t["distance_km"], 0.6, places=2)
        self.assertAlmostEqual(t["idle_s"], 29, delta=2)
        self.assertAlmostEqual(t["moving_s"], 60, delta=1)
        self.assertEqual(t["max_speed"], 36)
        self.assertEqual(t["harsh_accels"], 1)                         # 0 -> 36 in 1 s
        self.assertAlmostEqual(t["avg_moving_speed"], 36, delta=0.5)
        self.assertLessEqual(t["ended_at"], clk.t - 20)
        n = con.execute("SELECT COUNT(*) FROM snapshots WHERE idle=1").fetchone()[0]
        self.assertGreaterEqual(n, 28)


class TestServerAndMcp(unittest.IsolatedAsyncioTestCase):
    async def test_ble_relay_through_websocket_then_mcp(self):
        from aiohttp.test_utils import TestClient, TestServer
        import server
        path = os.path.join(tempfile.mkdtemp(), "car.db")
        app = server.make_app(path)
        emu = Elm327Emulator()
        async with TestClient(TestServer(app)) as client:
            ws = await client.ws_connect("/ws")
            await ws.send_json({"type": "connect", "mode": "ble"})
            readings, dtcs = 0, None
            while readings < 8 or dtcs is None:
                m = await asyncio.wait_for(ws.receive_json(), 10)
                if m["type"] == "relay_cmd":                           # act like Chrome + BLE scanner
                    await ws.send_json({"type": "relay_resp", "id": m["id"], "text": emu.handle(m["cmd"])})
                elif m["type"] == "readings":
                    readings += 1
                    self.assertIsNotNone(m["values"].get("rpm"))
                elif m["type"] == "dtcs":
                    dtcs = m
                elif m["type"] == "status" and m["state"] == "disconnected" and m["detail"]:
                    self.fail(m["detail"])
            self.assertEqual([c["code"] for c in dtcs["stored"]], ["P0171"])
            # clearing without the explicit confirmation must do nothing
            await ws.send_json({"type": "clear_dtcs"})
            await ws.send_json({"type": "disconnect"})
            await ws.close()
            trips = await (await client.get("/api/trips")).json()
            self.assertEqual(len(trips), 1)
            exp = await (await client.get("/api/export")).json()
            self.assertEqual(exp["format"], "carcare-obd-export")
            self.assertGreater(len(exp["trips"][0]["snapshots"]), 0)
            self.assertEqual(exp["dtc_scans"][0]["stored"][0]["code"], "P0171")
            self.assertNotIn("lat", json.dumps(exp["trips"][0]["snapshots"][:1]))
            self.assertEqual(trips[0]["source"], "Bluetooth (BLE) via Chrome")
        self.assertEqual(emu.car.stored, ["P0171"])

        try:
            import mcp  # noqa: F401  (optional extra; needs Python 3.10+)
        except ImportError:
            return
        os.environ["CARCARE_OBD_DB"] = path
        import importlib
        import mcp_server
        importlib.reload(mcp_server)
        ov = mcp_server.car_overview()
        self.assertEqual(ov["trips"]["count"], 1)
        self.assertEqual(ov["latest_fault_scan"]["stored"][0]["code"], "P0171")
        self.assertEqual(len(mcp_server.compare_trips(5)["trips"]), 1)
        self.assertIn("per_trip", mcp_server.idle_report(5))
        self.assertIn("readings", mcp_server.trip_details(1))
        with self.assertRaises(Exception):                             # read-only
            mcp_server._con().execute("DELETE FROM trips")


if __name__ == "__main__":
    unittest.main()
