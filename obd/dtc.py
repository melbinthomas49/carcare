"""Fault codes (DTCs): parsing ELM327 replies to modes 03 / 07 / 0A and explaining them simply.

Mode 03 = stored codes (these turn the check-engine light on)
Mode 07 = pending codes (seen once, not yet confirmed)
Mode 0A = permanent codes (only the car itself can clear these, after it re-tests)
"""
from __future__ import annotations

import re

KINDS = {
    "stored": ("03", 0x43, "Stored — confirmed fault; usually what turns the check-engine light on."),
    "pending": ("07", 0x47, "Pending — seen once, not confirmed yet. Keep an eye on it."),
    "permanent": ("0A", 0x4A, "Permanent — can't be erased by a scanner; clears itself after the car re-tests and passes."),
}

_SYSTEM = {"P": "Engine / transmission", "C": "Chassis (brakes, steering, suspension)",
           "B": "Body (airbags, A/C, lights, seats)", "U": "Network (communication between computers)"}

_P0_AREA = {
    "0": "fuel, air or emissions control",
    "1": "fuel and air measurement",
    "2": "fuel and air measurement (injector circuits)",
    "3": "ignition system or misfire",
    "4": "auxiliary emission controls (EGR, EVAP, catalyst)",
    "5": "vehicle speed, idle control or auxiliary inputs",
    "6": "engine computer or its output circuits",
    "7": "transmission",
    "8": "transmission",
    "9": "transmission",
    "A": "hybrid propulsion",
}

# Common generic codes, in plain English. (Severity: low / medium / high.)
COMMON = {
    "P0100": ("Air-flow (MAF) sensor circuit problem", "medium", "Check the MAF plug and the air filter box for leaks."),
    "P0101": ("Air-flow (MAF) sensor reading out of range", "medium", "Often a dirty MAF sensor or an air leak after it; MAF cleaner spray often fixes it."),
    "P0102": ("Air-flow (MAF) sensor signal too low", "medium", "Check the MAF connector and wiring."),
    "P0106": ("Intake pressure (MAP) sensor reading out of range", "medium", "Check the MAP sensor hose for cracks."),
    "P0110": ("Intake air temperature sensor circuit", "low", "Usually a sensor or connector fault."),
    "P0115": ("Coolant temperature sensor circuit", "medium", "Sensor or wiring; the temperature gauge may be wrong."),
    "P0116": ("Coolant temperature sensor reading implausible", "medium", "Sensor or a stuck thermostat."),
    "P0117": ("Coolant temperature sensor signal too low", "medium", "Sensor or wiring short."),
    "P0118": ("Coolant temperature sensor signal too high", "medium", "Sensor unplugged or wiring broken."),
    "P0120": ("Throttle position sensor circuit", "high", "Can cause limp mode; get it checked soon."),
    "P0121": ("Throttle position sensor reading out of range", "high", "Can cause hesitation or limp mode."),
    "P0125": ("Engine takes too long to warm up", "low", "Often a thermostat stuck open."),
    "P0128": ("Coolant stays below thermostat temperature", "low", "Thermostat stuck open — engine runs cool, uses more fuel."),
    "P0130": ("Front oxygen sensor circuit (bank 1)", "medium", "O2 sensor or wiring; affects fuel economy."),
    "P0131": ("Front oxygen sensor low voltage (bank 1)", "medium", "O2 sensor, or an exhaust leak before it."),
    "P0133": ("Front oxygen sensor slow to respond (bank 1)", "medium", "Ageing O2 sensor."),
    "P0134": ("Front oxygen sensor no activity (bank 1)", "medium", "O2 sensor or its heater has failed."),
    "P0135": ("Front oxygen sensor heater circuit (bank 1)", "low", "O2 sensor heater failed; replace the sensor."),
    "P0137": ("Rear oxygen sensor low voltage (bank 1)", "low", "Rear O2 sensor or exhaust leak."),
    "P0141": ("Rear oxygen sensor heater circuit (bank 1)", "low", "Rear O2 sensor heater failed."),
    "P0171": ("Engine running too lean (bank 1)", "medium", "Too much air or too little fuel: vacuum leak, dirty MAF or weak fuel pump."),
    "P0172": ("Engine running too rich (bank 1)", "medium", "Too much fuel: leaking injector, dirty MAF or high fuel pressure."),
    "P0174": ("Engine running too lean (bank 2)", "medium", "Vacuum leak, dirty MAF or weak fuel supply."),
    "P0175": ("Engine running too rich (bank 2)", "medium", "Leaking injector, dirty MAF or high fuel pressure."),
    "P0200": ("Fuel injector circuit", "high", "Injector or wiring; may cause misfires."),
    "P0217": ("Engine overheating", "high", "Stop and let it cool; check coolant level and fan."),
    "P0234": ("Turbo over-boost", "high", "Turbo boost control problem; avoid hard acceleration."),
    "P0299": ("Turbo under-boost", "medium", "Boost leak or turbo/actuator issue; car feels weak."),
    "P0300": ("Random / multiple cylinder misfire", "high", "Engine is misfiring. If the light is flashing, drive gently and get it checked — it can damage the catalytic converter."),
    "P0301": ("Cylinder 1 misfire", "high", "Spark plug, ignition coil or injector on cylinder 1."),
    "P0302": ("Cylinder 2 misfire", "high", "Spark plug, ignition coil or injector on cylinder 2."),
    "P0303": ("Cylinder 3 misfire", "high", "Spark plug, ignition coil or injector on cylinder 3."),
    "P0304": ("Cylinder 4 misfire", "high", "Spark plug, ignition coil or injector on cylinder 4."),
    "P0305": ("Cylinder 5 misfire", "high", "Spark plug, ignition coil or injector on cylinder 5."),
    "P0306": ("Cylinder 6 misfire", "high", "Spark plug, ignition coil or injector on cylinder 6."),
    "P0325": ("Knock sensor circuit", "medium", "Knock sensor or wiring; engine may lose some power."),
    "P0335": ("Crankshaft position sensor circuit", "high", "Engine may cut out or not start; get it checked."),
    "P0340": ("Camshaft position sensor circuit", "high", "Can cause hard starting or stalling."),
    "P0380": ("Glow plug circuit (diesel)", "medium", "Hard cold starts; check glow plugs / relay."),
    "P0400": ("EGR flow problem", "medium", "EGR valve stuck or passages clogged."),
    "P0401": ("EGR flow too low", "medium", "EGR passages clogged with carbon."),
    "P0402": ("EGR flow too high", "medium", "EGR valve stuck open; rough idle."),
    "P0420": ("Catalytic converter efficiency low (bank 1)", "medium", "Catalyst wearing out — or a faulty rear O2 sensor. Not urgent, but will fail emissions."),
    "P0430": ("Catalytic converter efficiency low (bank 2)", "medium", "Catalyst wearing out or rear O2 sensor."),
    "P0440": ("Fuel vapour (EVAP) system problem", "low", "Often a loose fuel cap."),
    "P0441": ("EVAP purge flow incorrect", "low", "Purge valve or hose."),
    "P0442": ("Small fuel vapour leak", "low", "Check the fuel cap first."),
    "P0446": ("EVAP vent control circuit", "low", "Vent valve or wiring."),
    "P0455": ("Large fuel vapour leak", "low", "Fuel cap missing/loose, or a cracked EVAP hose."),
    "P0456": ("Very small fuel vapour leak", "low", "Usually the fuel cap seal."),
    "P0500": ("Vehicle speed sensor", "medium", "Speedometer and gear shifts may act up."),
    "P0505": ("Idle control system", "medium", "Idle may hunt or stall; clean the throttle body."),
    "P0506": ("Idle speed lower than expected", "low", "Dirty throttle body or vacuum leak."),
    "P0507": ("Idle speed higher than expected", "low", "Vacuum leak or dirty throttle body."),
    "P0562": ("System voltage low", "medium", "Weak battery or alternator not charging."),
    "P0563": ("System voltage high", "medium", "Alternator over-charging."),
    "P0600": ("Engine computer communication fault", "high", "Get it checked by a mechanic."),
    "P0606": ("Engine computer internal fault", "high", "ECU problem; get it diagnosed."),
    "P0700": ("Transmission fault — ask the gearbox computer", "medium", "The gearbox has its own code; a mechanic's scanner can read it."),
    "P0715": ("Transmission input speed sensor", "medium", "Shifting may be harsh."),
    "P0720": ("Transmission output speed sensor", "medium", "Shifting and speedometer may act up."),
    "P0740": ("Torque converter clutch circuit", "medium", "Transmission issue; get it checked."),
    "P2002": ("Diesel particulate filter efficiency low", "medium", "DPF problem (diesel)."),
    "P242F": ("Diesel particulate filter ash restriction", "medium", "DPF needs cleaning or replacing (diesel)."),
    "P2463": ("Diesel particulate filter soot build-up", "medium", "Do a longer highway drive to regenerate the DPF (diesel)."),
    "P2135": ("Throttle / pedal position sensors disagree", "high", "Can cause limp mode; get it checked soon."),
    "U0100": ("Lost communication with engine computer", "high", "Wiring or ECU power problem."),
    "U0101": ("Lost communication with transmission computer", "high", "Wiring or TCM problem."),
    "U0121": ("Lost communication with ABS module", "medium", "ABS may be disabled."),
    "U0140": ("Lost communication with body control module", "medium", "Body electronics may misbehave."),
}


def decode_pair(a: int, b: int) -> str:
    letter = "PCBU"[a >> 6]
    return f"{letter}{(a >> 4) & 3}{a & 0xF:X}{b >> 4:X}{b & 0xF:X}"


def encode(code: str) -> tuple[int, int]:
    """Inverse of decode_pair (simulator + tests)."""
    letter = "PCBU".index(code[0])
    a = (letter << 6) | (int(code[1]) << 4) | int(code[2], 16)
    return a, int(code[3:5], 16)


def _messages(raw: str) -> list[list[int]]:
    """Split an ELM327 reply into messages (lists of bytes), reassembling CAN multi-frame replies."""
    msgs, frames = [], []
    for line in re.split(r"[\r\n]+", raw.upper()):
        line = line.strip().replace(" ", "")
        if not line or line.startswith("SEARCHING") or line in ("NODATA", ">"):
            continue
        m = re.match(r"^([0-9A-F]):([0-9A-F]*)$", line)
        if m:                                  # "0:43 04 01 33" style multi-frame
            frames.append(m.group(2))
            continue
        if re.fullmatch(r"[0-9A-F]{3}", line):  # multi-frame byte-count header, e.g. "00A"
            continue
        if re.fullmatch(r"[0-9A-F]+", line) and len(line) % 2 == 0:
            msgs.append(line)
    if frames:
        msgs.insert(0, "".join(frames))
    return [[int(h[i:i + 2], 16) for i in range(0, len(h), 2)] for h in msgs]


def parse(raw: str, kind: str, is_can: bool) -> list[str]:
    """Return the fault codes in an ELM327 reply to mode 03/07/0A (headers off)."""
    resp_byte = KINDS[kind][1]
    codes = []
    for msg in _messages(raw):
        if not msg or msg[0] != resp_byte:
            continue
        if is_can:
            count = msg[1] if len(msg) > 1 else 0
            data = msg[2:2 + 2 * count]
        else:
            data = msg[1:]
        for i in range(0, len(data) - 1, 2):
            if data[i] == 0 and data[i + 1] == 0:
                continue
            code = decode_pair(data[i], data[i + 1])
            if code not in codes:
                codes.append(code)
    return codes


def explain(code: str) -> dict:
    code = code.strip().upper()
    if not re.fullmatch(r"[PCBU][0-3][0-9A-F]{3}", code):
        return {"code": code, "title": "Not a valid OBD-II code", "severity": "unknown",
                "advice": "Codes look like P0301: a letter, then four digits/letters."}
    system = _SYSTEM[code[0]]
    generic = code[1] in "02"
    if code in COMMON:
        title, severity, advice = COMMON[code]
    else:
        area = _P0_AREA.get(code[2], "") if code[0] == "P" else ""
        title = f"{system} fault" + (f" in {area}" if area else "")
        severity = "medium"
        advice = ("This is a generic code; a quick search for the exact code plus your car model gives details."
                  if generic else
                  "This is a manufacturer-specific code; its exact meaning depends on your car's brand.")
    return {"code": code, "title": title, "severity": severity, "advice": advice,
            "system": system, "generic": generic}
