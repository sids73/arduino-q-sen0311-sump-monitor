# 💧 SEN0311 Distance Measurer

Monitors a sump pit with a DFRobot SEN0311 (A02YYUW) waterproof ultrasonic sensor mounted
above the water. The app measures the distance to the water, shows it on the UNO Q's LED
matrix, detects every sump pump run and records its high water mark, low water mark, pump
time and refill time, and serves a live web dashboard.

## Hardware

| SEN0311 wire | UNO Q |
|---|---|
| Red (VCC) | 5V |
| Black (GND) | GND |
| Green (sensor TX) | D0 (Serial1 RX) |
| Blue (sensor RX) | D1, or leave unconnected (selects the output mode) |

The sensor sends a 4-byte frame at 9600 baud: `0xFF, Data_H, Data_L, SUM`, where
`distance_mm = Data_H * 256 + Data_L` and `SUM = (0xFF + Data_H + Data_L) & 0xFF`.

**Why not `SoftwareSerial`:** `SoftwareSerial.h` only exists in the classic AVR cores (UNO R3,
Nano). The UNO Q's MCU runs the Zephyr-based core, which does not provide it and has no library
to install for it. The UNO Q has a free hardware UART on D0/D1 (`Serial1`), so the sketch uses
that instead.

## How it works

```
SEN0311 ──UART──> sketch (MCU) ──Bridge.notify("distance")──> main.py (Linux)
                     ^                                          │
                     └──────── Bridge.call("draw", frame) ──────┤
                                                                ├─> pump cycle detector
                                                                └─> Web UI (port 7000)
```

### Sketch (`sketch/sketch.ino`)
- Reads `Serial1`, resyncs on the `0xFF` header byte and drops frames with a bad checksum.
- Sends each valid distance to Python with `Bridge.notify("distance", mm)`.
- If no valid frame arrives for 1 s, sends `-1` ("no data") and prints a wiring hint.
- Draws whatever 8x13 frame Python sends through `Bridge.provide("draw", ...)`.

### Python (`python/main.py`)
- **Smoothing:** median of the last 10 readings (about 1 s). This removes single-reading
  spikes but keeps real steps.
- **LED matrix:** shows the distance in cm as 3 digits, plus a bar on the bottom row that
  grows as the water gets closer. Shows `---` when the sensor sends no data.
- **Logging:** prints a line only when the smoothed level moves 5 mm or more, or once a
  minute as a heartbeat. This keeps the log readable.
- **Pump cycle detector:** see below.
- **Web dashboard:** `WebUI` brick serving `assets/`, plus a `GET /api/state` endpoint that
  the page polls.

### Web dashboard (`assets/`)
The dashboard is served over HTTPS by a Caddy reverse proxy on `10.8.20.175`, which forwards
to port 7000 on the board. Port 7000 answers **only** that proxy (`ALLOWED_CLIENTS` in
`main.py`): any other client, including a browser opening `http://<board-ip>:7000` directly,
App Lab's "open app" link and requests from the board itself, gets `403 Forbidden`. Each
refused address is logged once (`Web: refused request from ...`). To allow another
address, add it to `ALLOWED_CLIENTS` and restart the app.

It shows:
- Tiles with the current level, pump status and number of cycles counted.
- A chart of the last hour of levels. Higher on the chart means a fuller pit. Each point is
  the median of 30 s of readings, which hides the sensor's few-mm echo flicker. Shaded,
  numbered bands mark pump runs, from pump start through the 30 s settling check. An amber
  zone marks where the pump normally switches on (242–252 mm, `TRIGGER_ZONE_MM`) and a green
  zone where the water settles after a pump-down (310–320 mm, `SETTLE_ZONE_MM`).
- A table of recent pump cycles: start time, high mark, low mark, drop, pump time and refill
  time.
- A **Configuration** tab (`#config`) where every constant in the table below can be changed.
  Changes are validated (range, whole numbers, and pairs that must stay in order such as
  alarm level < alarm clear level), apply immediately without a restart, and are saved to
  `data/settings.json`, which is reloaded at start (and kept out of git). Only values that
  differ from the defaults are saved, so "Reset all to defaults" brings back the values in
  `main.py`. Edited fields are marked in amber until saved. Shrinking the smoothing window,
  chart span or cycles kept drops the oldest entries.

## Pump cycle detection

The sensor looks down at the water, so the **distance grows when the water drops**. A pump run
shows up as the distance increasing much faster than the pit ever refills.

1. **Pump ON:** the level falls at 5 mm/s or more (`PUMP_START_RATE`), measured over a 2 s
   window (`RATE_WINDOW_S`). The run only counts if the water was at **260 mm or closer**
   just before the drop (`HIGH_WATER_MAX_MM`). The **high water mark** is the closest reading
   in that window.
2. **Drop ends:** the fall slows to under 1 mm/s (`PUMP_STOP_RATE`) for 3 s
   (`PUMP_STOP_HOLD_S`). The drop must be at least 50 mm (`MIN_DROP_MM`) and reach
   **295 mm or farther** (`LOW_WATER_MIN_MM`). Otherwise it is logged as not counted.
3. **Settling check:** for 30 s (`CONFIRM_HOLD_S`) the water must stay at 295 mm or farther.
   If it comes back above that mark, the run is rejected as an echo flip.
4. **Cycle recorded:** the **low water mark** is the median level during the settling check,
   which is where the water actually settled rather than a turbulence peak. The refill time
   is the time from the previous cycle's end to this cycle's start.

Log lines to look for:

```
Pump ON: high water mark 246 mm
Pump OFF?: 246 -> 360 mm, checking the level stays down for 30 s
Pump OFF: cycle #1 - high 246 mm -> low 327 mm (81 mm drop) in 5.8 s
```

## Pump failure alarm

The pump normally switches on at 242–252 mm. If the smoothed level stays at **220 mm or
closer** (`ALARM_MM`) for 20 s (`ALARM_HOLD_S`), the water has risen well past the point where
the pump should have run, so the app raises an alarm:

- a red, pulsing warning banner with a ⚠ icon at the top of the dashboard (and ⚠ in the tab title),
- the Pump tile switches to "Check pump",
- the chart draws a dashed alarm line and plots the level in red wherever it is above that line,
- a log line: `ALARM: water at 215 mm, above the 220 mm alarm line for 20 s - the pump may have failed`.

The alarm clears once the water is back at 235 mm or farther (`ALARM_CLEAR_MM`). The 25 mm
margin above the highest observed trigger is several times the sensor's ~5 mm echo flicker, and
the hold time stops a single bad echo from raising it.

### Current constants

Defaults; all of them can be changed from the dashboard's Configuration tab.

| Constant | Value | Meaning |
|---|---|---|
| `SMOOTHING_WINDOW` | 10 | readings in the median filter (~1 s) |
| `RATE_WINDOW_S` | 2.0 s | span used to measure the rate of change |
| `PUMP_START_RATE` | 5.0 mm/s | falling this fast means the pump is running |
| `PUMP_STOP_RATE` | 1.0 mm/s | below this the drop has stopped... |
| `PUMP_STOP_HOLD_S` | 3.0 s | ...for this long |
| `HIGH_WATER_MAX_MM` | 260 mm | a real run starts with the water at least this high |
| `LOW_WATER_MIN_MM` | 295 mm | ...and leaves it at least this low |
| `MIN_DROP_MM` | 50 mm | smallest drop that can count |
| `CONFIRM_HOLD_S` | 30 s | how long the water must stay down |
| `ALARM_MM` | 220 mm | water this close or closer means the pump didn't start... |
| `ALARM_HOLD_S` | 20 s | ...for this long raises the alarm |
| `ALARM_CLEAR_MM` | 235 mm | the alarm clears once the water is back past this |
| `HISTORY_STEP_S` | 30 s | one chart point per 30 s (median) |
| `HISTORY_SPAN_S` | 3600 s | chart covers the last hour |
| `MAX_CYCLES_KEPT` | 50 | pump cycles listed in the table |
| `TRIGGER_ZONE_MIN_MM` / `_MAX_MM` | 242 / 252 mm | amber "pump switches on" zone |
| `SETTLE_ZONE_MIN_MM` / `_MAX_MM` | 310 / 320 mm | green "pump-down ends" zone |
| `USUAL_HIGH_WATER_MM` | 245 mm | usual pump start level, quoted in the alarm banner |
| `MAX_RANGE_CM` | 450 cm | full scale of the LED matrix proximity bar |
| `LOG_CHANGE_MM` | 5 mm | log when the level moves this much... |
| `LOG_INTERVAL_S` | 60 s | ...or this often |

## How the detector was tuned

The constants come from trial and error against real pump runs. Each version was checked
against the logs and against a pump run seen in person (cycle #6, around 7:09 pm).

1. **Rate-only detection:** a fast fall started a run and `MIN_DROP_MM = 30` filtered noise.
   The sloshing right after every run kept starting false runs of 11–29 mm.
2. **Bigger minimum drop and a settling check:** `MIN_DROP_MM = 60`, plus a 30 s check that
   rejected a run if the water rose more than 15 mm above the deepest reading. The sloshing
   was no longer counted, but **5 of 11 real runs were rejected**. Turbulence pushed the
   deepest reading to 330–385 mm, and when the water settled at about 310 mm that looked like
   a bounce back.
3. **Fixed water marks (current):** the logs showed every real run starting at **242–252 mm**
   and settling at **310–320 mm**, while sloshing always started at 310–334 mm. Comparing
   against fixed marks (260 mm and 295 mm) instead of the turbulent peak counts every real
   run and blocks all of the sloshing. Checked by hand against the logged runs: 11 of 11 real
   runs counted, no false runs. The first live run after the change (246 → 360 mm peak,
   settling at about 311–340 mm) was counted correctly, and no false runs followed it.

## Observations about the pit

Measured on the night of 2026-12-06:

| | Value |
|---|---|
| Pump switches on at | 242–252 mm (usually ~245 mm) |
| Water settles after the pump stops at | 310–320 mm |
| Turbulence reads briefly up to | ~385 mm |
| Drop per run | ~65–75 mm (settled) |
| Pump run time | ~4–8 s |
| Refill time while raining | 8–18 min, longer when the pit stalls |

**Sawtooth while refilling.** The rising level reads as two ~5 mm steps up, then a ~6 mm jump
back, over and over. The pump is off, so the water can't really fall. The jumps are already in
the raw readings, and near the top the reading flips between two fixed values (244/248 mm).
The most likely cause is a second echo from the pit wall, the discharge pipe or the float,
alongside the water surface. This has not been confirmed. Pointing the sensor straight down,
away from pipes and walls, usually helps. The 30 s chart median hides it, and it is far too
small to affect pump detection.

**Refill curve.** For the first ~8 minutes the refill fits a first-order equation:

```
dy/dt = -(y - y_eq) / τ    →    y(t) = y_eq + (y0 - y_eq) · e^(-t/τ)
```

Here y is the sensor distance, y0 ≈ 311 mm (settled after a run), y_eq ≈ 243–245 mm and
τ ≈ 4–5 min. Physically, groundwater flows in faster the further the pit is below the
surrounding water table (A·dh/dt = k·(H_table − h), τ = A/k). After ~9 minutes the rise is
slower than one exponential predicts (τ closer to 6–8 min). That suggests a second, slower
effect, such as the local water table being drawn down by each run.

**Stalls near the trigger.** The level the refill heads towards (~243–245 mm) sits almost
exactly at the pump's switch-on level. When the rain stops, the pit can sit just below the
trigger for a long time (seen: 244–248 mm for well over 15 minutes). This explains why refill
times vary so much (8–36 min). The pump keeps the water table right around the foundation
near its own trigger level. Rain raises the regional water table and brings the runs back.
A long refill time therefore means the water table is low.

## Known limitations

- Settings survive a restart, but cycle history and chart history are kept in memory only. Restarting the app resets the
  cycle counter, the cycle table and the chart.
- The app's log lines don't carry timestamps. The dashboard's `/api/state` endpoint has the
  timestamped history.
- The first cycle after a stall reports a long refill time that includes the stall.
- The water marks are specific to this pit, float and sensor position. If the sensor is
  moved, re-measure them from the logs and update `HIGH_WATER_MAX_MM` and `LOW_WATER_MIN_MM`.
