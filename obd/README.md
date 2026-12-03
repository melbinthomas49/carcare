# CarCare+ Live OBD Dashboard

A live dashboard for your car, read through an **ELM327 Bluetooth OBD-II scanner**,
running locally on your Mac at **http://127.0.0.1:8000**.

- Live cards with a 2-minute chart each — speed, RPM, engine load, coolant temp,
  throttle, intake air temp, air flow, battery voltage and everything else your car
  supports. Each card says in one line what's normal.
- **Only readings your car actually supports are shown** (detected on connect).
- **Check-engine card**: stored, pending and permanent fault codes, explained simply.
  Codes are **never cleared without asking you** first.
- **Every drive is saved** to a local SQLite database (`car.db`) as a trip.
- **Read-only MCP server**, so you can ask Claude Code about your car later.
- A **simulated car** to test everything without going to the car.

## What's in this folder

| File | What it does |
|---|---|
| `start.sh` | One-command start: installs Python packages the first time, then runs the server |
| `server.py` | Local web server, live websocket, scanner control |
| `elm327.py` | ELM327 driver (classic-Bluetooth serial port, BLE relay via Chrome, or simulator) |
| `pids.py` | The OBD-II readings: how to decode them and what "normal" means |
| `dtc.py` | Fault-code parsing and plain-English explanations |
| `db.py` | SQLite trips, snapshots and fault-code history |
| `simulator.py` | Fake car + fake ELM327 for testing |
| `mcp_server.py` | Read-only MCP server over `car.db` |
| `static/` | The dashboard page |
| `tests/` | Automated tests (`python3 -m unittest discover -s tests`) |

## 1. Test with the simulated car (no car needed)

```bash
cd obd
./start.sh
```

Open **http://127.0.0.1:8000** in **Google Chrome** and click **Start simulated car**.
The simulated car drives a stop-and-go city loop and has a few fault codes
(P0171 stored, P0442 pending), so you can try every card — including **Clear codes…**.

> First run needs Python 3.9 or newer — the one that comes with macOS is fine. If
> `python3` isn't found, run `xcode-select --install`, then try again.

## 2. Connect your real car — step by step

Your scanner (the orange/purple **"ELM327 Interface"**) is a **classic-Bluetooth**
scanner. The Mac sees it as a serial port after pairing.

**In the car**
1. Turn the **ignition ON** (or start the engine).
2. **Then** plug the scanner into the OBD port (16-pin, under the dashboard near the
   steering column). Its light comes on.
3. If a phone app (Car Scanner, Torque…) ever connected to it, close that app and turn
   off the phone's Bluetooth. Only one app can use the scanner at a time.

**On the Mac (sit in or next to the car)**

4. **System Settings → Bluetooth** → find **OBDII** (or OBD2 / V-LINK) → **Connect**.
   PIN: **1234** (or 0000). It may show "Connected" then drop to "Not connected" —
   that's normal for these scanners; the serial port is still created.
5. Check the port exists:
   ```bash
   ls /dev/cu.*
   ```
   You should see something like `/dev/cu.OBDII`.
6. Start the dashboard:
   ```bash
   cd obd
   ./start.sh
   ```
7. In Chrome open **http://127.0.0.1:8000** → under **Classic Bluetooth scanner** pick
   the port (the likely one has a ★) → **Connect scanner**.
   The first connect searches for your car's protocol and can take ~10–20 seconds.

You can also connect straight from the terminal:
```bash
./start.sh --serial /dev/cu.OBDII
```

**If something goes wrong** — copy the message from the *Connection log* and paste it
to Claude Code. Common fixes:

| Message | Fix |
|---|---|
| "No serial port found" | Pair the scanner in Bluetooth settings first (step 4). |
| "Couldn't open /dev/cu.OBDII … Resource busy" | Another app is using it. Close phone apps / other terminals, unplug & replug the scanner. |
| "The car didn't answer" | Ignition must be ON. Unplug the scanner, turn the ignition ON, plug it back in. |
| "Scanner stopped answering" | Bluetooth dropped. Unplug, replug, connect again. |
| Connected, but readings update slowly (about once a second) | Normal for older cars on the K-line protocol (the log shows "ISO 9141-2" or "ISO 14230-4"). CAN cars update about 4× a second. |

### If you get a BLE scanner instead ("Bluetooth 4.0 / BLE / iOS compatible")
BLE scanners don't pair in System Settings. Click **Connect via Chrome Bluetooth** and
pick the device ("OBD BLE", "OBDII", "IOS-Vlink", "Vgate"…). Chrome holds the Bluetooth
link and relays every command to the server. The first time, allow Chrome under
**System Settings → Privacy & Security → Bluetooth → Google Chrome**.

## 3. Ask Claude about your car

The trips and fault codes live in `obd/car.db`. The MCP server needs **Python 3.10 or
newer** (the Python that ships with macOS is 3.9). If yours is older, install a newer
one first (`brew install python@3.12`), then rebuild the environment:

```bash
cd obd
rm -rf .venv && python3.12 -m venv .venv && ./start.sh --list-ports
```

Register the read-only MCP server once:

```bash
cd obd
claude mcp add carcare-obd -- "$(pwd)/.venv/bin/python" "$(pwd)/mcp_server.py"
```

(Or just open Claude Code inside the `obd/` folder — `.mcp.json` here registers it
for that folder.) Then ask things like:

- *Read the fault codes and explain them. What should I check first?*
- *Compare my last 5 trips. Where am I idling the most?*

Tools it offers: `car_overview`, `list_trips`, `trip_details`, `compare_trips`,
`idle_report`, `fault_codes`, `explain_fault_code`. It opens the database read-only,
so it can't change data or clear codes.

**"Where am I idling?"** needs locations: tick **Save location** on the dashboard
while driving (Chrome asks for permission). Without it you still get *when* and *how
long* you idled.

## How trips are recorded

- A trip starts when the engine is running (RPM > 300) and ends 20 s after the engine
  stops or the scanner disconnects.
- A snapshot of all readings is stored once a second.
- Idle = engine running and speed under 2 km/h. Harsh acceleration/braking = speed
  changing by 10 km/h or more within one second.

## Please note

- **Don't look at the screen while driving.** Give the laptop to a passenger, or look
  after you've parked.
- **Unplug the scanner after use** — left plugged in, it slowly drains the car battery.
- **Not every car gives every reading.** Fuel level, odometer and oil temperature are
  often in the manufacturer's own protocol and won't show up.
- **A fault code is a clue, not a diagnosis.** Old codes can linger. Clearing a code
  doesn't fix the problem — show it to a mechanic.

## Next: the CarCare+ website

This local version is step 1. Next, the same dashboard becomes a **Live OBD** tab on
the CarCare+ site, linked to your vehicles in Firestore, with trip summaries and fault
codes saved to your account and sent to AI Diagnosis.
