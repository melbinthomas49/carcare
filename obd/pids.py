"""Standard OBD-II mode 01 readings: how to decode them and what "normal" looks like.

Each entry is keyed by a short name used everywhere else (websocket messages,
SQLite snapshots, the MCP server). ``pid`` is the two-hex-digit mode 01 PID.
``battery`` is special: it comes from the ELM327's own ``ATRV`` voltmeter, so
every car "supports" it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class Reading:
    key: str
    pid: Optional[str]          # mode 01 PID ("0C") or None for ATRV
    name: str
    unit: str
    nbytes: int
    decode: Callable[[list[int]], float]
    normal: str                 # one plain-English line shown under the card
    lo: float                   # chart scale
    hi: float
    fast: bool = False          # polled every cycle (vs. rotated in slowly)
    warn: Optional[Callable[[float], Optional[str]]] = None  # returns "warning"/"critical"/None
    digits: int = 0


def _pct(b):
    return b[0] * 100 / 255


def _temp(b):
    return b[0] - 40


def _trim(b):
    return (b[0] - 128) * 100 / 128


def _coolant_warn(v):
    if v >= 112:
        return "critical"
    if v >= 106:
        return "warning"
    return None


def _battery_warn(v):
    if v < 11.8 or v > 15.2:
        return "critical"
    if v < 12.2 or v > 14.8:
        return "warning"
    return None


def _trim_warn(v):
    if abs(v) >= 20:
        return "critical"
    if abs(v) >= 10:
        return "warning"
    return None


def _oil_warn(v):
    if v >= 135:
        return "critical"
    if v >= 120:
        return "warning"
    return None


READINGS: list[Reading] = [
    Reading("speed", "0D", "Speed", "km/h", 1, lambda b: b[0],
            "Your road speed as the engine computer sees it; usually a few % below the speedometer.",
            0, 160, fast=True),
    Reading("rpm", "0C", "Engine RPM", "rpm", 2, lambda b: (b[0] * 256 + b[1]) / 4,
            "Warm idle is about 650–950 rpm; a cold engine idles higher for a minute or two.",
            0, 6000, fast=True),
    Reading("load", "04", "Engine load", "%", 1, _pct,
            "15–35% at idle or cruising; near 100% only when you floor it.",
            0, 100, fast=True),
    Reading("throttle", "11", "Throttle", "%", 1, _pct,
            "Throttle valve opening. Idle sits around 10–20% on many cars, not zero.",
            0, 100, fast=True),
    Reading("pedal", "49", "Accelerator pedal", "%", 1, _pct,
            "How far your foot presses the pedal; idle reads a small fixed number.",
            0, 100, fast=True),
    Reading("maf", "10", "Air flow (MAF)", "g/s", 2, lambda b: (b[0] * 256 + b[1]) / 100,
            "Air entering the engine. Roughly 2–7 g/s at idle for a small car; rises with throttle.",
            0, 100, fast=True, digits=1),
    Reading("map", "0B", "Intake pressure (MAP)", "kPa", 1, lambda b: b[0],
            "25–45 kPa at idle; close to outside air pressure (~100 kPa) at full throttle.",
            0, 255),
    Reading("coolant", "05", "Coolant temp", "°C", 1, _temp,
            "Normal once warm: 85–105 °C. Above ~110 °C is overheating — stop safely.",
            -20, 130, warn=_coolant_warn),
    Reading("intake_temp", "0F", "Intake air temp", "°C", 1, _temp,
            "Usually outside temperature plus 5–20 °C; hotter in traffic.",
            -20, 80),
    Reading("battery", None, "Battery voltage", "V", 0, lambda b: 0.0,
            "Engine off: 12.4–12.7 V. Engine running: 13.7–14.7 V (alternator charging).",
            10, 16, warn=_battery_warn, digits=1),
    Reading("module_voltage", "42", "ECU supply voltage", "V", 2,
            lambda b: (b[0] * 256 + b[1]) / 1000,
            "What the engine computer sees; should match the battery voltage closely.",
            10, 16, warn=_battery_warn, digits=1),
    Reading("fuel_level", "2F", "Fuel level", "%", 1, _pct,
            "Fuel tank level. Many cars don't report this over standard OBD.",
            0, 100),
    Reading("oil_temp", "5C", "Oil temp", "°C", 1, _temp,
            "Normal once warm: 90–120 °C. Oil warms up slower than coolant.",
            -20, 150, warn=_oil_warn),
    Reading("ambient_temp", "46", "Outside air temp", "°C", 1, _temp,
            "Outside temperature from the car's own sensor.",
            -20, 55),
    Reading("timing", "0E", "Ignition timing", "°", 1, lambda b: b[0] / 2 - 64,
            "Spark advance before top dead centre; 5–20° at idle is typical (petrol).",
            -20, 60, digits=1),
    Reading("stft1", "06", "Short-term fuel trim", "%", 1, _trim,
            "Quick fuel corrections; should flicker around 0, within ±10%.",
            -25, 25, warn=_trim_warn, digits=1),
    Reading("ltft1", "07", "Long-term fuel trim", "%", 1, _trim,
            "Learned fuel correction; within ±10% is healthy. Large positive = vacuum leak or weak fuel supply.",
            -25, 25, warn=_trim_warn, digits=1),
    Reading("fuel_rate", "5E", "Fuel rate", "L/h", 2, lambda b: (b[0] * 256 + b[1]) / 20,
            "Fuel being used right now. Around 0.5–1 L/h at idle for a small engine.",
            0, 30, digits=1),
    Reading("baro", "33", "Barometric pressure", "kPa", 1, lambda b: b[0],
            "Outside air pressure: ~101 kPa at sea level, lower in the hills.",
            60, 110),
    Reading("run_time", "1F", "Time since engine start", "s", 2, lambda b: b[0] * 256 + b[1],
            "Seconds since the engine was started this time.",
            0, 7200),
    Reading("dist_mil", "21", "Distance with check-engine light on", "km", 2,
            lambda b: b[0] * 256 + b[1],
            "Should be 0. Anything else means the check-engine light has been on for that distance.",
            0, 1000),
    Reading("dist_cleared", "31", "Distance since codes cleared", "km", 2,
            lambda b: b[0] * 256 + b[1],
            "How far the car has driven since fault codes were last cleared (or battery disconnected).",
            0, 10000),
]

BY_KEY = {r.key: r for r in READINGS}
BY_PID = {r.pid: r for r in READINGS if r.pid}


def supported_from_bitmask(base: int, data: list[int]) -> set[int]:
    """Decode a 0100/0120/0140... reply (4 data bytes) into the set of supported PID numbers."""
    out = set()
    for i in range(32):
        byte, bit = divmod(i, 8)
        if byte < len(data) and data[byte] & (0x80 >> bit):
            out.add(base + i + 1)
    return out


def bitmask_for(base: int, pids: set[int]) -> list[int]:
    """Inverse of supported_from_bitmask (used by the simulator)."""
    data = [0, 0, 0, 0]
    for p in pids:
        i = p - base - 1
        if 0 <= i < 32:
            data[i // 8] |= 0x80 >> (i % 8)
    return data


def status(reading: Reading, value: float) -> Optional[str]:
    return reading.warn(value) if reading.warn else None
