import statistics
import time
from collections import deque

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
TRIGGER_ZONE_MM = (242, 252)  # where the pump switches on
SETTLE_ZONE_MM = (310, 320)  # where the water settles after a pump-down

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
        "trigger_zone_mm": TRIGGER_ZONE_MM,
        "settle_zone_mm": SETTLE_ZONE_MM,
    }


web_ui = WebUI()
web_ui.expose_api("GET", "/api/state", get_state)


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
