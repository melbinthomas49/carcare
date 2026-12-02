"""SQLite storage: every drive becomes a trip, with once-a-second snapshots and fault-code scans."""
from __future__ import annotations

import json
import os
import sqlite3
import time

DEFAULT_DB = os.environ.get("CARCARE_OBD_DB",
                            os.path.join(os.path.dirname(os.path.abspath(__file__)), "car.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at REAL NOT NULL, ended_at REAL,
  source TEXT, protocol TEXT,
  distance_km REAL DEFAULT 0, duration_s REAL DEFAULT 0,
  moving_s REAL DEFAULT 0, idle_s REAL DEFAULT 0,
  max_speed REAL, avg_moving_speed REAL, max_rpm REAL,
  max_coolant REAL, min_battery REAL, max_battery REAL,
  harsh_accels INTEGER DEFAULT 0, harsh_brakes INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS snapshots (
  trip_id INTEGER NOT NULL REFERENCES trips(id),
  ts REAL NOT NULL, data TEXT NOT NULL,
  idle INTEGER DEFAULT 0, lat REAL, lon REAL
);
CREATE INDEX IF NOT EXISTS snapshots_trip ON snapshots(trip_id, ts);
CREATE TABLE IF NOT EXISTS dtc_scans (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, trip_id INTEGER,
  mil_on INTEGER, stored TEXT, pending TEXT, permanent TEXT
);
CREATE TABLE IF NOT EXISTS dtc_clears (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, codes TEXT
);
CREATE TABLE IF NOT EXISTS car (key TEXT PRIMARY KEY, value TEXT);
"""


def connect(path=DEFAULT_DB, readonly=False):
    if readonly:
        if not os.path.exists(path):
            raise FileNotFoundError(f"No database yet at {path} — run the dashboard first.")
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(path)
        con.executescript(SCHEMA)
    con.row_factory = sqlite3.Row
    return con


def set_car_info(con, info: dict):
    for k, v in info.items():
        con.execute("INSERT OR REPLACE INTO car(key, value) VALUES (?, ?)", (k, json.dumps(v)))
    con.commit()


def save_dtc_scan(con, result: dict, trip_id=None):
    con.execute("INSERT INTO dtc_scans(ts, trip_id, mil_on, stored, pending, permanent) "
                "VALUES (?,?,?,?,?,?)",
                (time.time(), trip_id, result.get("mil_on"), json.dumps(result.get("stored")),
                 json.dumps(result.get("pending")), json.dumps(result.get("permanent"))))
    con.commit()


def save_dtc_clear(con, codes):
    con.execute("INSERT INTO dtc_clears(ts, codes) VALUES (?, ?)", (time.time(), json.dumps(codes)))
    con.commit()


class TripRecorder:
    """Turns the live stream of readings into trips.

    A trip starts when the engine is running (rpm > 300) and ends after the engine
    has been off — or the scanner disconnected — for ``end_after`` seconds.
    """
    RUNNING_RPM = 300
    IDLE_SPEED = 2          # km/h
    HARSH = 10              # km/h gained/lost per second

    def __init__(self, con, source="", protocol="", end_after=20, clock=time.time):
        self.con, self.source, self.protocol = con, source, protocol
        self.end_after, self.clock = end_after, clock
        self.trip_id = None
        self.last_ts = None
        self.last_speed = None
        self.last_speed_ts = None
        self.last_running = None
        self.last_snapshot = 0.0
        self.pos = (None, None)
        self.s = {}

    def set_position(self, lat, lon):
        self.pos = (lat, lon)

    def _start(self, now):
        cur = self.con.execute("INSERT INTO trips(started_at, source, protocol) VALUES (?,?,?)",
                               (now, self.source, self.protocol))
        self.con.commit()
        self.trip_id = cur.lastrowid
        self.s = dict(distance_km=0.0, moving_s=0.0, idle_s=0.0, max_speed=0.0, max_rpm=0.0,
                      max_coolant=None, min_battery=None, max_battery=None,
                      harsh_accels=0, harsh_brakes=0)
        self.last_ts, self.last_speed, self.last_speed_ts = now, None, None

    def update(self, values: dict, now=None):
        """Feed the latest readings (dict key->value). Returns the current trip id (or None)."""
        now = self.clock() if now is None else now
        rpm, speed = values.get("rpm"), values.get("speed")
        running = rpm is not None and rpm > self.RUNNING_RPM
        if running:
            self.last_running = now
        if self.trip_id is None:
            if running:
                self._start(now)
            else:
                return None
        elif self.last_running is not None and now - self.last_running > self.end_after:
            self.finish(now)
            return None

        s = self.s
        dt = max(0.0, min(5.0, now - self.last_ts))
        self.last_ts = now
        if speed is not None:
            s["distance_km"] += speed * dt / 3600
            s["max_speed"] = max(s["max_speed"], speed)
            if running and speed < self.IDLE_SPEED:
                s["idle_s"] += dt
            elif speed >= self.IDLE_SPEED:
                s["moving_s"] += dt
            # speed change measured over >= 1 s, so sensor jitter at 4 Hz isn't "harsh"
            if self.last_speed is None:
                self.last_speed, self.last_speed_ts = speed, now
            elif now - self.last_speed_ts >= 1.0:
                rate = (speed - self.last_speed) / (now - self.last_speed_ts)
                if rate >= self.HARSH:
                    s["harsh_accels"] += 1
                elif rate <= -self.HARSH:
                    s["harsh_brakes"] += 1
                self.last_speed, self.last_speed_ts = speed, now
        if rpm is not None:
            s["max_rpm"] = max(s["max_rpm"], rpm)
        for key, field, fn in (("coolant", "max_coolant", max), ("battery", "min_battery", min),
                               ("battery", "max_battery", max)):
            v = values.get(key)
            if v is not None:
                s[field] = v if s[field] is None else fn(s[field], v)

        if now - self.last_snapshot >= 1.0:
            self.last_snapshot = now
            idle = int(bool(running and speed is not None and speed < self.IDLE_SPEED))
            self.con.execute("INSERT INTO snapshots(trip_id, ts, data, idle, lat, lon) "
                             "VALUES (?,?,?,?,?,?)",
                             (self.trip_id, now, json.dumps({k: round(v, 2) for k, v in values.items()
                                                             if v is not None}),
                              idle, *self.pos))
            self._write(now)
        return self.trip_id

    def _write(self, now):
        s = self.s
        avg = s["distance_km"] / (s["moving_s"] / 3600) if s["moving_s"] > 0 else 0
        self.con.execute(
            "UPDATE trips SET ended_at=?, duration_s=?-started_at, distance_km=?, moving_s=?, "
            "idle_s=?, max_speed=?, avg_moving_speed=?, max_rpm=?, max_coolant=?, min_battery=?, "
            "max_battery=?, harsh_accels=?, harsh_brakes=? WHERE id=?",
            (now, now, s["distance_km"], s["moving_s"], s["idle_s"], s["max_speed"], avg,
             s["max_rpm"], s["max_coolant"], s["min_battery"], s["max_battery"],
             s["harsh_accels"], s["harsh_brakes"], self.trip_id))
        self.con.commit()

    def finish(self, now=None):
        if self.trip_id is None:
            return
        now = self.clock() if now is None else now
        end = min(now, (self.last_running or now))
        self._write(end)
        self.trip_id = None

    def summary(self):
        if self.trip_id is None:
            return None
        row = self.con.execute("SELECT * FROM trips WHERE id=?", (self.trip_id,)).fetchone()
        return dict(row) if row else None
