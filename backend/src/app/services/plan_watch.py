"""Plan watch: is every thermostat in automatic mode following its plan?

Seen twice on this installation (Esszimmer 2026-11-01, Wohnzimmer 2026-11-27):
shortly after a plan change the HmIP-WTH-1 kept the setpoint of the previous
block past the next switching time, although the CCU had the new plan and no
settings were pending. Switching the room to manual and back to automatic
made it take the plan value at once. The cause in the device is unknown.

Every 5 minutes (from the dew point monitor round) :func:`tick` reads each
room's ``:1`` VALUES and the active profile from MASTER (local XML-RPC, no
radio traffic). A room counts as stuck only if all of this holds:

* automatic mode, no boost, no open window, no profile transfer running
* the setpoint differs from the plan, and the current block began at least
  ``PLAN_WATCH_GRACE_MINUTES`` (15) ago
* the setpoint is exactly the value of the *previous* block -- a value turned
  by hand on the device is any other number and is left alone

Then the app switches the room to manual and back to automatic, once per
block. Still stuck at the next round: a device-health warning, no second try.
``PLAN_WATCH_CORRECT=0`` turns the correction off (warning right away).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import climate_schedule, profile_transfer
from .ccu import profiles as prof
from .ccu import schedule
from .ccu.errors import CcuError
from .ccu.state import read_state

log = logging.getLogger(__name__)

_TOLERANCE = 0.05
_TOGGLE_PAUSE_SECONDS = 2.0
_lock = threading.Lock()
# room -> {"key": (date, block start), "corrected": bool, "stuck": bool, ...}
_episodes: dict[str, dict] = {}


def grace_minutes() -> int:
    try:
        return int(os.getenv("PLAN_WATCH_GRACE_MINUTES", ""))
    except ValueError:
        return 15


def correct_enabled() -> bool:
    return os.getenv("PLAN_WATCH_CORRECT", "1").strip().lower() not in ("0", "false", "no", "aus")


@dataclass
class RoomPlan:
    room: str
    setpoint: float | None
    plan: float | None          # what the active profile says now
    previous: float | None      # the block before (yesterday's last one after midnight)
    block_start: tuple[str, int] | None   # (ISO date, minute of day) of the current block
    minutes_in_block: int | None
    automatic: bool             # AUTO, no boost, window closed


def _blocks(master: dict, profile: int, day: datetime) -> list[schedule.Block]:
    return schedule.blocks_from_master(master, profile, schedule.DAYS[day.weekday()])


def read_room(xmlrpc, room_devices, local: datetime) -> RoomPlan:
    """Setpoint and plan of one room at *local* time; ``None`` fields if unreadable."""
    empty = RoomPlan(room_devices.room, None, None, None, None, None, False)
    try:
        state = read_state(xmlrpc, None, room_devices, full=False, valve=False)
        master = xmlrpc.get_paramset(room_devices.thermostat_channel, "MASTER")
    except CcuError:
        log.debug("plan watch: %s not readable", room_devices.room, exc_info=True)
        return empty
    automatic = state.mode_code == 0 and not state.boost and not state.window_open
    if state.active_profile is None:
        return RoomPlan(room_devices.room, state.set_temperature, None, None, None, None,
                        automatic)
    minute = local.hour * 60 + local.minute
    today = _blocks(master, state.active_profile, local)
    index = next((i for i, b in enumerate(today) if b.start <= minute < b.end), None)
    if index is None:
        return RoomPlan(room_devices.room, state.set_temperature, None, None, None, None,
                        automatic)
    if index > 0:
        previous: float | None = today[index - 1].temp
    else:
        yesterday = _blocks(master, state.active_profile, local - timedelta(days=1))
        previous = yesterday[-1].temp if yesterday else None
    block = today[index]
    return RoomPlan(room_devices.room, state.set_temperature, block.temp, previous,
                    (local.date().isoformat(), block.start), minute - block.start, automatic)


def is_stuck(p: RoomPlan, grace: int) -> bool:
    if (not p.automatic or p.setpoint is None or p.plan is None or p.previous is None
            or p.minutes_in_block is None):
        return False
    return (
        p.minutes_in_block >= grace
        and abs(p.setpoint - p.plan) > _TOLERANCE
        and abs(p.setpoint - p.previous) < _TOLERANCE
    )


def _correct(xmlrpc, room_devices, sleep) -> bool:
    try:
        prof.set_mode(xmlrpc, room_devices.wth_address, 1)
        sleep(_TOGGLE_PAUSE_SECONDS)
        prof.set_mode(xmlrpc, room_devices.wth_address, 0)
    except CcuError:
        log.warning("plan watch: %s could not be switched manual -> automatic",
                    room_devices.room, exc_info=True)
        return False
    return True


def tick(xmlrpc, device_map, now: float | None = None, *, sleep=time.sleep) -> dict[str, RoomPlan]:
    """One round over all rooms; returns what was read (also for the room history)."""
    now = now if now is not None else time.time()
    local = datetime.fromtimestamp(now, climate_schedule.tz())
    plans = {name: read_room(xmlrpc, device_map.room(name), local)
             for name in device_map.room_names}
    if profile_transfer.is_running():
        return plans  # plans are being rewritten right now: judge next round
    grace, correct = grace_minutes(), correct_enabled()
    with _lock:
        for name, p in plans.items():
            if not is_stuck(p, grace):
                _episodes.pop(name, None)
                continue
            episode = _episodes.get(name)
            if episode is None or episode["key"] != p.block_start:
                episode = {"key": p.block_start, "corrected": False, "stuck": False}
                _episodes[name] = episode
                if correct:
                    log.info("plan watch: %s holds %s instead of %s, manual -> automatic",
                             name, p.setpoint, p.plan)
                    episode["corrected"] = _correct(xmlrpc, device_map.room(name), sleep)
                    episode["stuck"] = not episode["corrected"]
                else:
                    episode["stuck"] = True
            else:
                episode["stuck"] = True       # the correction did not help
            episode.update(setpoint=p.setpoint, plan=p.plan)
    return plans


def stuck_rooms() -> dict[str, tuple[float, float]]:
    """Rooms to warn about: room -> (setpoint, plan)."""
    with _lock:
        return {room: (e["setpoint"], e["plan"]) for room, e in _episodes.items() if e["stuck"]}


def reset() -> None:
    with _lock:
        _episodes.clear()
