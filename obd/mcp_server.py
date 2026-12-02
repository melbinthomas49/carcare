#!/usr/bin/env python3
"""Read-only MCP server over the dashboard's SQLite database.

Lets Claude Code answer questions like "Read the fault codes and explain them" or
"Compare my last 5 trips. Where am I idling the most?". It opens the database in
read-only mode, so it can never change anything (and can't clear fault codes).

Register it (from the obd/ folder):
    claude mcp add carcare-obd -- python3 "$(pwd)/mcp_server.py"
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db    # noqa: E402
import dtc   # noqa: E402
import pids  # noqa: E402

try:                                   # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:
    try:                               # mcp 1.x
        from mcp.server.fastmcp import FastMCP as _Server
    except ImportError:
        sys.exit("The 'mcp' package isn't installed. It needs Python 3.10 or newer — see README "
                 "(\"Ask Claude about your car\"). The dashboard itself works without it.")

DB_PATH = os.environ.get("CARCARE_OBD_DB", db.DEFAULT_DB)
mcp = _Server("carcare-obd", instructions=(
    "Read-only access to the user's car data recorded by the CarCare+ live OBD dashboard: "
    "trips (once-a-second snapshots of speed, rpm, temperatures, voltage…), idle time and "
    "fault-code scans. All times are local. Fault codes are clues, not diagnoses — suggest a "
    "mechanic for anything serious. This server cannot clear codes or change data."))


def _con():
    return db.connect(DB_PATH, readonly=True)


def _when(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else None


def _trip_row(r):
    d = dict(r)
    dur = d.get("duration_s") or 0
    return {
        "trip_id": d["id"], "started": _when(d["started_at"]), "ended": _when(d["ended_at"]),
        "duration_min": round(dur / 60, 1), "distance_km": round(d["distance_km"] or 0, 2),
        "idle_min": round((d["idle_s"] or 0) / 60, 1),
        "idle_share_pct": round(100 * (d["idle_s"] or 0) / dur, 1) if dur else 0,
        "avg_moving_speed_kmh": round(d["avg_moving_speed"] or 0, 1),
        "max_speed_kmh": round(d["max_speed"] or 0), "max_rpm": round(d["max_rpm"] or 0),
        "max_coolant_c": d["max_coolant"], "battery_v_range": [d["min_battery"], d["max_battery"]],
        "harsh_accelerations": d["harsh_accels"], "harsh_brakes": d["harsh_brakes"],
        "source": d["source"],
    }


def _idle_stretches(con, trip_id, min_s=20):
    rows = con.execute("SELECT ts, idle, lat, lon FROM snapshots WHERE trip_id=? ORDER BY ts",
                       (trip_id,)).fetchall()
    out, start = [], None
    for r in rows + [None]:
        if r is not None and r["idle"]:
            start = start or r
            last = r
        elif start is not None:
            secs = last["ts"] - start["ts"] + 1
            if secs >= min_s:
                out.append({"trip_id": trip_id, "from": _when(start["ts"]), "seconds": round(secs),
                            "lat": start["lat"], "lon": start["lon"]})
            start = None
    return out


@mcp.tool()
def car_overview() -> dict:
    """What we know about the car: scanner/protocol, which readings it supports, trip totals,
    and the most recent fault-code scan."""
    con = _con()
    car = {r["key"]: json.loads(r["value"]) for r in con.execute("SELECT key, value FROM car")}
    tot = con.execute("SELECT COUNT(*) n, SUM(distance_km) km, SUM(duration_s) s, SUM(idle_s) idle, "
                      "MIN(started_at) first, MAX(started_at) last FROM trips").fetchone()
    conn = car.get("last_connection", {})
    return {
        "scanner": conn.get("elm_version"), "protocol": conn.get("protocol"),
        "connection": conn.get("source"),
        "supported_readings": [f"{pids.BY_KEY[k].name} ({pids.BY_KEY[k].unit})"
                               for k in conn.get("supported", []) if k in pids.BY_KEY],
        "last_connected": _when(car.get("last_connected_at")),
        "trips": {"count": tot["n"], "total_km": round(tot["km"] or 0, 1),
                  "total_hours": round((tot["s"] or 0) / 3600, 2),
                  "total_idle_hours": round((tot["idle"] or 0) / 3600, 2),
                  "first": _when(tot["first"]), "last": _when(tot["last"])},
        "latest_fault_scan": fault_codes()["latest_scan"],
    }


@mcp.tool()
def list_trips(limit: int = 10) -> list[dict]:
    """Most recent trips (newest first) with distance, duration, idle time and peak values."""
    con = _con()
    rows = con.execute("SELECT * FROM trips ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),))
    return [_trip_row(r) for r in rows]


@mcp.tool()
def trip_details(trip_id: int) -> dict:
    """One trip in detail: summary plus min / average / max of every recorded reading,
    and the longest idle stretches."""
    con = _con()
    t = con.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()
    if not t:
        return {"error": f"No trip {trip_id}"}
    stats: dict[str, list[float]] = {}
    for (data,) in con.execute("SELECT data FROM snapshots WHERE trip_id=?", (trip_id,)):
        for k, v in json.loads(data).items():
            stats.setdefault(k, []).append(v)
    readings = {}
    for k, vals in stats.items():
        r = pids.BY_KEY.get(k)
        readings[r.name if r else k] = {"unit": r.unit if r else "", "min": round(min(vals), 1),
                                        "avg": round(statistics.fmean(vals), 1),
                                        "max": round(max(vals), 1), "normal": r.normal if r else ""}
    idle = sorted(_idle_stretches(con, trip_id), key=lambda x: -x["seconds"])[:10]
    n = con.execute("SELECT COUNT(*) FROM snapshots WHERE trip_id=?", (trip_id,)).fetchone()[0]
    return {"summary": _trip_row(t), "readings": readings, "longest_idles": idle, "snapshots": n}


@mcp.tool()
def compare_trips(n: int = 5) -> dict:
    """Side-by-side comparison of the last n trips, with averages, so trends stand out."""
    trips = list_trips(n)
    if not trips:
        return {"trips": [], "note": "No trips recorded yet."}
    keys = ["distance_km", "duration_min", "idle_min", "idle_share_pct", "avg_moving_speed_kmh",
            "max_speed_kmh", "max_coolant_c", "harsh_accelerations", "harsh_brakes"]
    avg = {k: round(statistics.fmean([t[k] for t in trips if t[k] is not None] or [0]), 1) for k in keys}
    most_idle = max(trips, key=lambda t: t["idle_share_pct"])
    return {"trips": trips, "averages": avg,
            "most_idle_trip": {"trip_id": most_idle["trip_id"], "started": most_idle["started"],
                               "idle_share_pct": most_idle["idle_share_pct"]}}


@mcp.tool()
def idle_report(n: int = 5) -> dict:
    """Where and when the engine idles (running, not moving) over the last n trips.
    Locations are only available if 'Save location' was ticked on the dashboard."""
    con = _con()
    ids = [r["id"] for r in con.execute("SELECT id FROM trips ORDER BY id DESC LIMIT ?", (n,))]
    stretches = [s for i in ids for s in _idle_stretches(con, i)]
    spots: dict[tuple, dict] = {}
    for s in stretches:
        if s["lat"] is None:
            continue
        key = (round(s["lat"], 3), round(s["lon"], 3))          # ~100 m grid
        spot = spots.setdefault(key, {"lat": key[0], "lon": key[1], "seconds": 0, "times": 0})
        spot["seconds"] += s["seconds"]
        spot["times"] += 1
    per_trip = [{"trip_id": t["trip_id"], "started": t["started"], "idle_min": t["idle_min"],
                 "idle_share_pct": t["idle_share_pct"]} for t in list_trips(n)]
    return {
        "per_trip": per_trip,
        "longest_idles": sorted(stretches, key=lambda s: -s["seconds"])[:10],
        "top_idle_locations": sorted(spots.values(), key=lambda s: -s["seconds"])[:5],
        "location_note": None if spots else
        "No locations saved. Tick 'Save location' on the dashboard to record where idling happens.",
    }


@mcp.tool()
def fault_codes() -> dict:
    """Latest stored / pending / permanent fault codes with plain-English explanations,
    plus every code ever seen and any times codes were cleared."""
    con = _con()
    scans = con.execute("SELECT * FROM dtc_scans ORDER BY ts DESC").fetchall()
    latest = None
    if scans:
        s = scans[0]
        latest = {"scanned": _when(s["ts"]), "check_engine_light_on": None if s["mil_on"] is None else bool(s["mil_on"])}
        for kind in dtc.KINDS:
            codes = json.loads(s[kind]) if s[kind] else []
            latest[kind] = [dtc.explain(c) for c in codes or []]
    seen: dict[str, dict] = {}
    for s in scans:
        for kind in dtc.KINDS:
            for c in json.loads(s[kind]) if s[kind] else []:
                e = seen.setdefault(c, {"code": c, "first_seen": _when(s["ts"]), "kinds": set()})
                e["first_seen"] = _when(s["ts"])
                e["kinds"].add(kind)
    clears = [{"when": _when(r["ts"]), "codes": json.loads(r["codes"])}
              for r in con.execute("SELECT * FROM dtc_clears ORDER BY ts DESC LIMIT 20")]
    return {"latest_scan": latest,
            "history": [{**v, "kinds": sorted(v["kinds"]), **{"title": dtc.explain(k)["title"]}}
                        for k, v in seen.items()],
            "clears": clears,
            "reminder": "Fault codes are clues, not a diagnosis. Clearing them doesn't fix the cause."}


@mcp.tool()
def explain_fault_code(code: str) -> dict:
    """Explain any OBD-II fault code (e.g. P0301) in plain English."""
    return dtc.explain(code)


if __name__ == "__main__":
    if "--check" in sys.argv:          # quick self-test without an MCP client
        print(json.dumps({"overview": car_overview(), "compare": compare_trips(5),
                          "idle": idle_report(5)}, indent=2, default=str)[:3000])
        sys.exit(0)
    mcp.run()
