import json
import statistics
import time
from collections import deque
from pathlib import Path

import numpy as np
from arduino.app_bricks.web_ui import WebUI
from arduino.app_utils import App, Bridge, Frame

# 3x5 digit font, one string per row
FONT = {
    "0": ["111", "101", "101", "101", "111"],
    "1": ["010", "110", "010", "010", "111"],
    "2": ["111", "001", "111", "100", "111"],
    "3": ["111", "001", "111", "001", "111"],
    "4": ["101", "101", "111", "001", "001"],
    "5": ["111", "100", "111", "001", "111"],
    "6": ["111", "100", "111", "101", "111"],
    "7": ["111", "001", "010", "010", "010"],
    "8": ["111", "101", "111", "101", "111"],
    "9": ["111", "101", "111", "001", "111"],
    "-": ["000", "000", "111", "000", "000"],
}

MAX_RANGE_CM = 450  # SEN0311 maximum range
SMOOTHING_WINDOW = 10  # median over the last N readings (~1 s at the sensor's ~10 Hz)

LOG_CHANGE_MM = 5  # log when the smoothed level moves at least this much
LOG_INTERVAL_S = 60  # otherwise log a heartbeat line this often

# Pump cycle detection. Distance grows as the water drops, so the pump running
# shows up as the distance increasing much faster than the sump ever fills.
RATE_WINDOW_S = 2.0  # measure the level's rate of change over this span
PUMP_START_RATE = 5.0  # mm/s of falling water that means the pump is running
PUMP_STOP_RATE = 1.0  # below this the drop has stopped...
PUMP_STOP_HOLD_S = 3.0  # ...for this long, so the pump has switched off
MIN_DROP_MM = 50  # ignore "cycles" smaller than this (splashes, echo flips)
# Water marks measured from the logs: the pump kicks in at 242-252 mm and the pit
# settles at 310-320 mm once it stops (turbulence briefly reads up to ~385 mm).
HIGH_WATER_MAX_MM = 260  # a real run starts with the water at least this high
LOW_WATER_MIN_MM = 295  # ...and leaves it at least this low
# A real pump-down leaves the water low until the pit refills; an echo flip snaps
# back within seconds. Only count a drop once the level has stayed down this long.
CONFIRM_HOLD_S = 30
# Observed ranges, shaded on the dashboard chart
TRIGGER_ZONE_MIN_MM, TRIGGER_ZONE_MAX_MM = 242, 252  # where the pump switches on
SETTLE_ZONE_MIN_MM, SETTLE_ZONE_MAX_MM = 310, 320  # where the water settles after a pump-down

# Pump failure alarm. The pump normally switches on at 242-252 mm and the reading
# flickers by ~5 mm, so water at 220 mm or closer means the pump didn't start.
USUAL_HIGH_WATER_MM = 245  # where the pump normally kicks in (shown on the dashboard)
ALARM_MM = 220  # alarm when the smoothed level is this close or closer...
ALARM_HOLD_S = 20  # ...for this long, so a stray echo can't raise it
ALARM_CLEAR_MM = 235  # clear once the water is back below this (hysteresis)

# Web dashboard history
HISTORY_SPAN_S = 3600  # keep the last hour of levels for the chart
HISTORY_STEP_S = 30  # one chart point every 30 s: the median of that span's readings
MAX_CYCLES_KEPT = 50  # cycles listed in the dashboard table

# Web access: the dashboard is served over HTTPS by a Caddy reverse proxy, and
# port 7000 answers only that proxy. Not in the Configuration tab on purpose.
ALLOWED_CLIENTS = {"10.8.20.175"}

# Every constant above except ALLOWED_CLIENTS can be changed from the dashboard's Configuration tab.
# The values above are the defaults; changes are saved here and reloaded at start.
SETTINGS_FILE = Path(__file__).resolve().parent.parent / "data" / "settings.json"

# (name, group, label, unit, type, min, max, help) for each setting
SETTINGS = [
    ("SMOOTHING_WINDOW", "Sensor", "Smoothing window", "readings", int, 1, 100,
     "Median over the last N readings (the sensor sends ~10 per second)."),
    ("MAX_RANGE_CM", "Sensor", "Sensor maximum range", "cm", int, 10, 999,
     "Full scale of the LED matrix proximity bar."),
    ("RATE_WINDOW_S", "Pump detection", "Rate window", "s", float, 0.5, 30,
     "Span the level's rate of change is measured over."),
    ("PUMP_START_RATE", "Pump detection", "Pump start rate", "mm/s", float, 0.5, 100,
     "Water falling this fast means the pump is running."),
    ("PUMP_STOP_RATE", "Pump detection", "Pump stop rate", "mm/s", float, 0.1, 100,
     "Below this the drop has stopped..."),
    ("PUMP_STOP_HOLD_S", "Pump detection", "Pump stop hold", "s", float, 0.5, 60,
     "...for this long, so the pump has switched off."),
    ("MIN_DROP_MM", "Pump detection", "Minimum drop", "mm", int, 1, 1000,
     "Drops smaller than this are not counted (splashes, echo flips)."),
    ("HIGH_WATER_MAX_MM", "Pump detection", "High water mark", "mm", int, 30, 4500,
     "A real run starts with the water at this distance or closer."),
    ("LOW_WATER_MIN_MM", "Pump detection", "Low water mark", "mm", int, 30, 4500,
     "...and leaves it at this distance or farther."),
    ("CONFIRM_HOLD_S", "Pump detection", "Settling check", "s", int, 0, 600,
     "How long the water must stay past the low water mark before a run counts."),
    ("ALARM_MM", "Pump failure alarm", "Alarm level", "mm", int, 30, 4500,
     "Alarm when the water is at this distance or closer..."),
    ("ALARM_HOLD_S", "Pump failure alarm", "Alarm hold", "s", int, 0, 3600,
     "...for this long, so a stray echo can't raise it."),
    ("ALARM_CLEAR_MM", "Pump failure alarm", "Alarm clear level", "mm", int, 30, 4500,
     "The alarm clears once the water is back at this distance or farther."),
    ("USUAL_HIGH_WATER_MM", "Pump failure alarm", "Usual pump start level", "mm", int, 30, 4500,
     "Where the pump normally switches on; quoted in the alarm banner."),
    ("TRIGGER_ZONE_MIN_MM", "Chart", "Pump switch-on zone from", "mm", int, 30, 4500,
     "Closest end of the amber zone."),
    ("TRIGGER_ZONE_MAX_MM", "Chart", "Pump switch-on zone to", "mm", int, 30, 4500,
     "Farthest end of the amber zone."),
    ("SETTLE_ZONE_MIN_MM", "Chart", "Pump-down end zone from", "mm", int, 30, 4500,
     "Closest end of the green zone."),
    ("SETTLE_ZONE_MAX_MM", "Chart", "Pump-down end zone to", "mm", int, 30, 4500,
     "Farthest end of the green zone."),
    ("HISTORY_SPAN_S", "Chart", "Chart span", "s", int, 300, 86400,
     "How much history the chart keeps and shows."),
    ("HISTORY_STEP_S", "Chart", "Chart step", "s", int, 1, 3600,
     "One chart point per this many seconds: the median of that span's readings."),
    ("MAX_CYCLES_KEPT", "Chart", "Cycles kept", "cycles", int, 1, 1000,
     "Pump cycles listed in the table."),
    ("LOG_CHANGE_MM", "Logging", "Log on change", "mm", int, 1, 1000,
     "Log a line when the smoothed level moves at least this much..."),
    ("LOG_INTERVAL_S", "Logging", "Heartbeat interval", "s", int, 1, 86400,
     "...or this often otherwise."),
]
DEFAULTS = {name: globals()[name] for name, *_ in SETTINGS}
# Pairs that must stay in order: (smaller, larger)
ORDERED = [
    ("PUMP_STOP_RATE", "PUMP_START_RATE"),
    ("HIGH_WATER_MAX_MM", "LOW_WATER_MIN_MM"),
    ("ALARM_MM", "ALARM_CLEAR_MM"),
    ("TRIGGER_ZONE_MIN_MM", "TRIGGER_ZONE_MAX_MM"),
    ("SETTLE_ZONE_MIN_MM", "SETTLE_ZONE_MAX_MM"),
    ("HISTORY_STEP_S", "HISTORY_SPAN_S"),
]

samples = deque(maxlen=SMOOTHING_WINDOW)
latest_mm = None
last_logged_mm = None
last_log_time = 0.0
level_history = deque(maxlen=HISTORY_SPAN_S // HISTORY_STEP_S)  # (unix time, mm)
history_bucket = {"start": None, "levels": []}  # readings collected for the next chart point
current = {"distance_mm": None, "raw_mm": None}
alarm = {"active": False, "since": None, "peak_mm": None, "above_since": None}


def update_alarm(now: float, distance_mm: int):
    """Raise the pump failure alarm once the water has stayed at ALARM_MM or
    closer for ALARM_HOLD_S; clear it when the water is back past ALARM_CLEAR_MM."""
    if distance_mm <= ALARM_MM:
        if alarm["above_since"] is None:
            alarm["above_since"] = now
        if alarm["active"]:
            alarm["peak_mm"] = min(alarm["peak_mm"], distance_mm)
        elif now - alarm["above_since"] >= ALARM_HOLD_S:
            alarm.update(active=True, since=alarm["above_since"], peak_mm=distance_mm)
            print(
                f"ALARM: water at {distance_mm} mm, above the {ALARM_MM} mm alarm line "
                f"for {ALARM_HOLD_S} s - the pump may have failed",
                flush=True,
            )
        return
    alarm["above_since"] = None
    if alarm["active"] and distance_mm >= ALARM_CLEAR_MM:
        print(
            f"ALARM cleared: water back down to {distance_mm} mm "
            f"(peaked at {alarm['peak_mm']} mm)",
            flush=True,
        )
        alarm.update(active=False, since=None, peak_mm=None)


class PumpCycleDetector:
    """Spots each pump run from the smoothed level: the high water mark where
    the drop starts, the low water mark where it ends, and how long it took."""

    def __init__(self):
        self.history = deque()  # (time, distance_mm) over the last RATE_WINDOW_S
        self.pumping = False
        self.cycle_count = 0
        self.cycles = deque(maxlen=MAX_CYCLES_KEPT)  # newest last
        self.last_cycle_end = None
        self.high_mm = self.high_time = None  # closest water seen before/at pump start
        self.low_mm = self.low_time = None  # farthest water seen while pumping
        self.slow_since = None
        self.confirm_since = None  # set while checking that the level stays down
        self.confirm_levels = []  # levels seen during that check

    def update(self, now: float, distance_mm: int):
        if self.confirm_since is not None:
            self._confirm(now, distance_mm)
            return

        self.history.append((now, distance_mm))
        while now - self.history[0][0] > RATE_WINDOW_S:
            self.history.popleft()
        oldest_time, oldest_mm = self.history[0]
        if now - oldest_time < RATE_WINDOW_S / 2:
            return  # not enough history yet to measure a rate
        rate = (distance_mm - oldest_mm) / (now - oldest_time)  # mm/s, + = water falling

        if not self.pumping:
            # The high mark is the nearest water in the window just before the drop
            self.high_time, self.high_mm = min(self.history, key=lambda s: s[1])
            # Sloshing in an empty pit also moves fast; only a full pit can start a run
            if rate >= PUMP_START_RATE and self.high_mm <= HIGH_WATER_MAX_MM:
                self.pumping = True
                self.low_time, self.low_mm = now, distance_mm
                self.slow_since = None
                print(f"Pump ON: high water mark {self.high_mm} mm", flush=True)
            return

        if distance_mm > self.low_mm:
            self.low_time, self.low_mm = now, distance_mm
        if rate >= PUMP_STOP_RATE:
            self.slow_since = None
            return
        if self.slow_since is None:
            self.slow_since = now
        if now - self.slow_since >= PUMP_STOP_HOLD_S:
            self._end_drop(now)

    def _end_drop(self, now: float):
        self.history.clear()
        drop_mm = self.low_mm - self.high_mm
        if drop_mm < MIN_DROP_MM or self.low_mm < LOW_WATER_MIN_MM:
            self.pumping = False
            print(
                f"Pump OFF: {self.high_mm} -> {self.low_mm} mm doesn't reach the "
                f"low water mark ({LOW_WATER_MIN_MM} mm), not counted",
                flush=True,
            )
            return
        # Big enough: now make sure the water stays down before counting it
        self.confirm_since = now
        self.confirm_levels = []
        print(
            f"Pump OFF?: {self.high_mm} -> {self.low_mm} mm, "
            f"checking the level stays down for {CONFIRM_HOLD_S} s",
            flush=True,
        )

    def _confirm(self, now: float, distance_mm: int):
        # Compare against the fixed low water mark, not the peak: turbulence spikes
        # the peak well past where the water actually settles
        if distance_mm < LOW_WATER_MIN_MM:
            self.confirm_since = None
            self.pumping = False
            print(
                f"Pump OFF: rejected - level bounced back to {distance_mm} mm "
                f"(above the {LOW_WATER_MIN_MM} mm low water mark), not a real pump run",
                flush=True,
            )
            return
        self.confirm_levels.append(distance_mm)
        if now - self.confirm_since >= CONFIRM_HOLD_S:
            self.confirm_since = None
            self.pumping = False
            # Report where the water settled rather than the turbulent peak
            self.low_mm = round(statistics.median(self.confirm_levels))
            self._record_cycle()

    def _record_cycle(self):
        drop_mm = self.low_mm - self.high_mm
        self.cycle_count += 1
        pump_s = self.low_time - self.high_time
        refill_s = None
        fill = ""
        if self.last_cycle_end is not None:
            refill_s = self.high_time - self.last_cycle_end
            fill = f", refilled in {format_duration(refill_s)}"
        self.last_cycle_end = self.low_time
        wall_offset = time.time() - time.monotonic()
        self.cycles.append({
            "number": self.cycle_count,
            "started_at": self.high_time + wall_offset,
            "high_mm": self.high_mm,
            "low_mm": self.low_mm,
            "drop_mm": drop_mm,
            "pump_s": round(pump_s, 1),
            "refill_s": None if refill_s is None else round(refill_s),
            "confirmed_at": time.time(),  # end of the settling check
        })
        print(
            f"Pump OFF: cycle #{self.cycle_count} - high {self.high_mm} mm -> "
            f"low {self.low_mm} mm ({drop_mm} mm drop) in {pump_s:.1f} s{fill}",
            flush=True,
        )


def format_duration(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


pump = PumpCycleDetector()
started_at = time.time()


def get_state():
    """Everything the web dashboard shows, polled by assets/app.js."""
    return {
        "now": time.time(),
        "started_at": started_at,
        "distance_mm": current["distance_mm"],
        "raw_mm": current["raw_mm"],
        "pumping": pump.pumping,
        "cycle_count": pump.cycle_count,
        "cycles": list(pump.cycles),
        "history": list(level_history),
        "max_range_mm": MAX_RANGE_CM * 10,
        "alarm": alarm["active"],
        "alarm_since": alarm["since"],
        "alarm_peak_mm": alarm["peak_mm"],
        "alarm_mm": ALARM_MM,
        "usual_high_mm": USUAL_HIGH_WATER_MM,
        "trigger_zone_mm": [TRIGGER_ZONE_MIN_MM, TRIGGER_ZONE_MAX_MM],
        "settle_zone_mm": [SETTLE_ZONE_MIN_MM, SETTLE_ZONE_MAX_MM],
        "smoothing_window": SMOOTHING_WINDOW,
        "history_span_s": HISTORY_SPAN_S,
        "history_step_s": HISTORY_STEP_S,
    }


def validate_settings(values: dict) -> tuple[dict, dict]:
    """Check values against SETTINGS: returns (clean values, errors by name)."""
    clean, errors = {}, {}
    for name, _, label, unit, kind, lo, hi, _ in SETTINGS:
        if name not in values:
            continue
        v = values[name]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            errors[name] = "must be a number"
        elif kind is int and v != int(v):
            errors[name] = "must be a whole number"
        elif not lo <= v <= hi:
            errors[name] = f"must be between {lo} and {hi} {unit}"
        else:
            clean[name] = kind(v)
    merged = {**{n: globals()[n] for n in DEFAULTS}, **clean}
    labels = {name: label for name, _, label, *_ in SETTINGS}
    for small, large in ORDERED:
        if small not in errors and large not in errors and merged[small] >= merged[large]:
            errors[small] = f"must be less than {labels[large]} ({merged[large]})"
    return clean, errors


def apply_settings(values: dict):
    """Switch the running app over to new settings."""
    global samples, level_history
    globals().update(values)
    # Resize the rolling buffers, keeping their newest entries
    samples = deque(samples, maxlen=SMOOTHING_WINDOW)
    level_history = deque(level_history, maxlen=HISTORY_SPAN_S // HISTORY_STEP_S)
    pump.cycles = deque(pump.cycles, maxlen=MAX_CYCLES_KEPT)


def save_settings():
    """Store the settings that differ from the defaults."""
    changed = {n: globals()[n] for n, d in DEFAULTS.items() if globals()[n] != d}
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(changed, indent=2))


def load_settings():
    if not SETTINGS_FILE.exists():
        return
    try:
        values = json.loads(SETTINGS_FILE.read_text())
        clean, errors = validate_settings(values)
    except (OSError, ValueError, AttributeError) as e:
        print(f"Settings: can't read {SETTINGS_FILE} ({e}), using defaults", flush=True)
        return
    if errors:
        print(f"Settings: invalid saved values {errors}, using defaults", flush=True)
        return
    apply_settings(clean)
    print(f"Settings: loaded {clean}", flush=True)


def get_config():
    """Settings for the Configuration tab, grouped in display order."""
    return {
        "settings": [
            {
                "name": name, "group": group, "label": label, "unit": unit,
                "type": kind.__name__, "min": lo, "max": hi, "help": help_text,
                "value": globals()[name], "default": DEFAULTS[name],
            }
            for name, group, label, unit, kind, lo, hi, help_text in SETTINGS
        ]
    }


def set_config(payload: dict):
    """Save settings from the Configuration tab: {"values": {...}} or {"reset": true}."""
    values = dict(DEFAULTS) if payload.get("reset") else payload.get("values", {})
    clean, errors = validate_settings(values)
    if errors:
        return {"ok": False, "errors": errors}
    apply_settings(clean)
    print(f"Settings: changed {clean}", flush=True)
    try:
        save_settings()
    except OSError as e:
        print(f"Settings: can't save to {SETTINGS_FILE} ({e})", flush=True)
        return {"ok": True, "warning": f"Applied, but not saved: {e}", **get_config()}
    return {"ok": True, **get_config()}


class OnlyFromProxy:
    """ASGI middleware: answer only requests from ALLOWED_CLIENTS (the Caddy HTTPS
    proxy), so the dashboard can't be reached over plain HTTP on port 7000.
    Uvicorn only trusts X-Forwarded-For from 127.0.0.1, so the address checked is
    the real peer and can't be faked with a header."""

    def __init__(self, app):
        self.app = app
        self.rejected = set()  # addresses already logged

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = (scope.get("client") or ("",))[0].removeprefix("::ffff:")
            if host not in ALLOWED_CLIENTS:
                if host not in self.rejected:
                    self.rejected.add(host)
                    print(f"Web: refused request from {host} (only {', '.join(ALLOWED_CLIENTS)} allowed)", flush=True)
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send({
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                })
                await send({"type": "http.response.body", "body": b"Forbidden: open this dashboard through its HTTPS address.\n"})
                return
        await self.app(scope, receive, send)


load_settings()

web_ui = WebUI()
web_ui.app.add_middleware(OnlyFromProxy)
web_ui.expose_api("GET", "/api/state", get_state)
web_ui.expose_api("GET", "/api/config", get_config)
web_ui.expose_api("POST", "/api/config", set_config)


def on_distance(distance_mm: int):
    """Called by the sketch with each new reading (-1 means no data)."""
    global latest_mm
    if distance_mm < 0:
        samples.clear()
    else:
        samples.append(distance_mm)
    latest_mm = distance_mm


Bridge.provide("distance", on_distance)


def render(distance_mm: int) -> Frame:
    """Draw the distance in cm as 3 digits plus a proximity bar on the bottom row."""
    pixels = np.zeros((8, 13), dtype=np.uint8)

    if distance_mm < 0:
        text = "---"
        cm = None
    else:
        cm = min(round(distance_mm / 10), 999)
        text = f"{cm:>3}"

    # 3 digits, 3 px wide with 1 px gap -> 11 columns, centered (col 1..11)
    for i, ch in enumerate(text):
        glyph = FONT.get(ch)
        if glyph is None:
            continue
        x0 = 1 + i * 4
        for y, row in enumerate(glyph):
            for dx, bit in enumerate(row):
                if bit == "1":
                    pixels[1 + y, x0 + dx] = 7

    # Bottom row: bar that grows as the object gets closer
    if cm is not None:
        closeness = 1 - min(cm, MAX_RANGE_CM) / MAX_RANGE_CM
        pixels[7, : round(closeness * 13)] = 3

    return Frame(pixels)


def log_reading(distance_mm: int, raw_mm: int, count: int):
    """Log only when the level moves by LOG_CHANGE_MM, sensor data stops/resumes,
    or LOG_INTERVAL_S has passed since the last line."""
    global last_logged_mm, last_log_time
    now = time.monotonic()
    if distance_mm < 0:
        if last_logged_mm != -1:
            print("No data from sensor", flush=True)
            last_logged_mm, last_log_time = -1, now
        return
    if (
        last_logged_mm is None
        or last_logged_mm < 0
        or abs(distance_mm - last_logged_mm) >= LOG_CHANGE_MM
        or now - last_log_time >= LOG_INTERVAL_S
    ):
        print(
            f"Distance: {distance_mm} mm ({distance_mm / 10:.1f} cm) "
            f"[raw {raw_mm} mm, median of {count}] cycles: {pump.cycle_count}",
            flush=True,
        )
        last_logged_mm, last_log_time = distance_mm, now


def loop():
    global latest_mm
    if latest_mm is not None:
        raw_mm, latest_mm = latest_mm, None
        window = list(samples)
        distance_mm = round(statistics.median(window)) if window and raw_mm >= 0 else -1
        log_reading(distance_mm, raw_mm, len(window))
        current["distance_mm"] = distance_mm if distance_mm >= 0 else None
        current["raw_mm"] = raw_mm if raw_mm >= 0 else None
        if distance_mm >= 0:
            pump.update(time.monotonic(), distance_mm)
            now = time.time()
            update_alarm(now, distance_mm)
            # Chart point: median over HISTORY_STEP_S, plotted at the span's midpoint
            if history_bucket["start"] is None:
                history_bucket["start"] = now
            history_bucket["levels"].append(distance_mm)
            if now - history_bucket["start"] >= HISTORY_STEP_S:
                mid = (history_bucket["start"] + now) / 2
                level_history.append((round(mid, 1), round(statistics.median(history_bucket["levels"]))))
                history_bucket["start"], history_bucket["levels"] = None, []
        Bridge.call("draw", render(distance_mm).to_board_bytes())
    time.sleep(0.1)


App.run(user_loop=loop)
