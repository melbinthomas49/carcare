"""A fake car + fake ELM327, so the whole dashboard can be tested without a real car.

It speaks the same text protocol as a real scanner (AT commands, mode 01 PIDs,
fault codes) and drives a simple stop-and-go city loop: idle, accelerate,
cruise, brake, wait at a signal…
"""
from __future__ import annotations

import math
import random
import time

import dtc
import pids

SUPPORTED = {0x01, 0x04, 0x05, 0x06, 0x07, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11,
             0x1F, 0x20, 0x21, 0x2F, 0x31, 0x33, 0x40, 0x42, 0x46, 0x49}

# (duration s, target speed km/h) — a 2-minute city loop
CYCLE = [(12, 0), (10, 35), (14, 35), (8, 55), (18, 55), (8, 20), (10, 20), (8, 0),
         (14, 0), (12, 45), (6, 0)]


class Car:
    def __init__(self, seed=7, clock=time.monotonic):
        self.clock = clock
        self.t0 = clock()
        self.rng = random.Random(seed)
        self.speed = 0.0
        self.last = self.t0
        self.engine_on = True
        self.stored = ["P0171"]
        self.pending = ["P0442"]
        self.permanent = ["P0171"]
        self.dist_cleared = 1843

    def _target(self, t):
        t %= sum(d for d, _ in CYCLE)
        for d, v in CYCLE:
            if t < d:
                return v
            t -= d
        return 0

    def state(self):
        now = self.clock()
        t = now - self.t0
        dt = max(0.0, min(1.0, now - self.last))
        self.last = now
        target = self._target(t) if self.engine_on else 0
        accel = max(-8.0, min(6.0, (target - self.speed) * 0.8))   # km/h per s
        self.speed = max(0.0, self.speed + accel * dt)
        speed = self.speed + (self.rng.uniform(-0.6, 0.6) if self.speed > 3 else 0)
        if not self.engine_on:
            return {"rpm": 0, "speed": 0, "throttle": 0, "pedal": 0, "load": 0, "maf": 0,
                    "map": 100, "coolant": 60, "battery": 12.5}
        warm = min(1.0, t / 180)                                     # 3-minute warm-up
        coolant = 30 + 60 * warm + 1.5 * math.sin(t / 25)
        gear_ratios = [0, 120, 70, 48, 37, 30]                       # rpm per km/h
        gear = 1 if speed < 15 else 2 if speed < 28 else 3 if speed < 42 else 4 if speed < 60 else 5
        idle = 850 + 350 * (1 - warm)
        rpm = idle if speed < 4 else max(idle, speed * gear_ratios[gear])
        pushing = max(0.0, accel) / 6
        pedal = 15 + 60 * pushing if speed >= 1 or accel > 0 else 15
        throttle = 12 + 55 * pushing + (8 if speed > 30 else 0)
        load = 22 + 55 * pushing + speed * 0.12
        maf = 2.5 + rpm / 1000 * (1.2 + 5 * pushing) + self.rng.uniform(-0.2, 0.2)
        return {
            "rpm": rpm + self.rng.uniform(-15, 15), "speed": speed, "throttle": throttle,
            "pedal": pedal, "load": min(100, load), "maf": maf,
            "map": 32 + 60 * pushing, "coolant": coolant, "intake_temp": 34 + 6 * (1 - speed / 60),
            "ambient_temp": 29, "timing": 12 + 10 * (1 - pushing),
            "stft1": self.rng.uniform(-4, 4), "ltft1": 11.7,      # lean, matches P0171
            "fuel_level": 62 - t / 600, "baro": 100, "module_voltage": 14.2 + self.rng.uniform(-.1, .1),
            "battery": 14.1 + self.rng.uniform(-0.1, 0.1), "run_time": t,
            "dist_mil": 37, "dist_cleared": self.dist_cleared,
        }


def _encode(key, v):
    """Turn a physical value back into raw OBD bytes (inverse of pids.py decoders)."""
    c = lambda x: max(0, min(255, int(round(x))))          # noqa: E731
    two = lambda x: [c(int(x) >> 8), c(int(x) & 0xFF)]     # noqa: E731
    return {
        "rpm": lambda: two(v * 4), "speed": lambda: [c(v)],
        "load": lambda: [c(v * 255 / 100)], "throttle": lambda: [c(v * 255 / 100)],
        "pedal": lambda: [c(v * 255 / 100)], "fuel_level": lambda: [c(v * 255 / 100)],
        "maf": lambda: two(v * 100), "map": lambda: [c(v)], "baro": lambda: [c(v)],
        "coolant": lambda: [c(v + 40)], "intake_temp": lambda: [c(v + 40)],
        "ambient_temp": lambda: [c(v + 40)], "oil_temp": lambda: [c(v + 40)],
        "timing": lambda: [c((v + 64) * 2)], "stft1": lambda: [c(v * 128 / 100 + 128)],
        "ltft1": lambda: [c(v * 128 / 100 + 128)], "module_voltage": lambda: two(v * 1000),
        "run_time": lambda: two(v), "dist_mil": lambda: two(v), "dist_cleared": lambda: two(v),
        "fuel_rate": lambda: two(v * 20),
    }[key]()


class Elm327Emulator:
    def __init__(self, car: Car | None = None):
        self.car = car or Car()
        self.echo, self.spaces, self.searched = True, True, False

    def _fmt(self, data):
        return (" " if self.spaces else "").join(f"{b:02X}" for b in data)

    def _dtc_reply(self, resp, codes):
        data = [resp, len(codes)]
        for code in codes:
            data += list(dtc.encode(code))
        if len(data) <= 7:
            return self._fmt(data)
        # CAN multi-frame (ISO-TP) layout, as a real ELM327 prints it
        out, chunks = [f"{len(data):03X}"], [data[:6]] + [data[i:i + 7] for i in range(6, len(data), 7)]
        for i, ch in enumerate(chunks):
            out.append(f"{i % 16:X}: " + self._fmt(ch))
        return "\r".join(out)

    def handle(self, cmd: str) -> str:
        c = cmd.strip().upper().replace(" ", "")
        prefix = cmd.strip() + "\r" if self.echo else ""
        return prefix + self._answer(c) + "\r\r"

    def _answer(self, c: str) -> str:
        car = self.car
        if c == "ATZ":
            self.echo, self.spaces, self.searched = True, True, False
            return "\rELM327 v1.5"
        if c == "ATE0":
            self.echo = False
            return "OK"
        if c in ("ATS0", "ATS1"):
            self.spaces = c == "ATS1"
            return "OK"
        if c == "ATRV":
            return f"{car.state()['battery']:.1f}V"
        if c == "ATDPN":
            return "A6"
        if c == "ATDP":
            return "AUTO, ISO 15765-4 (CAN 11/500)"
        if c.startswith("AT"):
            return "OK"
        if not car.engine_on and c != "04":
            return "UNABLE TO CONNECT" if not self.searched else "NO DATA"
        pre = ""
        if not self.searched:
            self.searched = True
            pre = "SEARCHING...\r"
        if c in ("03", "07", "0A"):
            codes = {"03": car.stored, "07": car.pending, "0A": car.permanent}[c]
            return pre + self._dtc_reply(0x40 + int(c, 16), codes)
        if c == "04":
            car.stored, car.pending = [], []
            car.dist_cleared = 0
            return pre + "44"
        if len(c) == 4 and c.startswith("01"):
            pid = int(c[2:], 16)
            if pid % 0x20 == 0:
                return pre + self._fmt([0x41, pid] + pids.bitmask_for(pid, SUPPORTED))
            if pid not in SUPPORTED:
                return pre + "NO DATA"
            if pid == 0x01:
                a = (0x80 if car.stored else 0) | len(car.stored)
                return pre + self._fmt([0x41, 0x01, a, 0x07, 0x65, 0x00])
            key = pids.BY_PID[f"{pid:02X}"].key
            st = car.state()
            return pre + self._fmt([0x41, pid] + _encode(key, st[key]))
        return "?"
