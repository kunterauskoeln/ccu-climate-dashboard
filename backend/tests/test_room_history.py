"""app.services.room_history - temperature, plan and valve of one room."""
import json
from dataclasses import dataclass

from app.services import room_history as rh

H = 3600.0


def test_record_and_series_for_one_room():
    rh.record({"Bad": (22.14, 21.0, 0.4, 20.96), "Flur": (20.0, 18.0, 0.0, 18.0)}, now=1000.0)
    rh.record({"Bad": (22.5, None, None, None)}, now=1300.0)
    s = rh.series("Bad", 48, now=1400.0)
    assert s.times == [1000.0, 1300.0]
    assert s.temperature == [22.1, 22.5]
    assert s.plan == [21.0, None]
    assert s.valve == [40, None]
    assert s.setpoint == [21.0, None]


def test_unknown_room_is_empty():
    rh.record({"Bad": (22.0, 21.0, 0.4, 21.0)}, now=1000.0)
    s = rh.series("Keller", 48, now=1400.0)
    assert s.times == [] and s.temperature == [] and s.plan == [] and s.valve == [] and s.setpoint == []


def test_old_samples_are_dropped_after_72_hours():
    rh.record({"Bad": (20.0, 21.0, 0.1, 21.0)}, now=0.0)
    rh.record({"Bad": (21.0, 21.0, 0.2, 21.0)}, now=73 * H)
    assert rh.series("Bad", 72, now=73 * H).times == [73 * H]


def test_only_the_requested_window():
    for i in range(10):
        rh.record({"Bad": (20.0 + i, 21.0, 0.0, 21.0)}, now=i * 300.0)
    s = rh.series("Bad", 0.25, now=9 * 300.0)            # last 15 minutes
    assert s.times == [1800.0, 2100.0, 2400.0, 2700.0]
    assert s.temperature == [26.0, 27.0, 28.0, 29.0]


def test_a_pause_breaks_the_lines():
    rh.record({"Bad": (20.0, 21.0, 0.5, 21.0)}, now=0.0)
    rh.record({"Bad": (21.0, 21.0, 0.6, 21.0)}, now=2 * H)
    s = rh.series("Bad", 48, now=2 * H)
    assert s.times == [0.0, 300.0, 2 * H]
    assert s.temperature == [20.0, None, 21.0]
    assert s.plan == [21.0, None, 21.0]
    assert s.valve == [50, None, 60]
    assert s.setpoint == [21.0, None, 21.0]


def test_samples_survive_a_restart(tmp_path):
    rh.record({"Bad": (20.0, None, 0.5, None)}, now=1000.0)
    rh.reset()
    assert rh.series("Bad", 48, now=1100.0).plan == [None]
    assert rh.series("Bad", 48, now=1100.0).temperature == [20.0]


def test_a_damaged_file_starts_empty():
    with open(rh._PATH, "w", encoding="utf-8") as handle:
        json.dump({"samples": [[1.0, {"Bad": [20.0]}]]}, handle)
    rh.reset()
    assert rh.series("Bad", 48, now=2.0).times == []


@dataclass
class SnapRoom:
    room: str
    temperature: float | None
    valve: float | None


def test_collect_stores_temperature_plan_valve_and_setpoint():
    from app.services.plan_watch import RoomPlan
    plans = {"Bad": RoomPlan("Bad", 21.0, 24.5, 18.0, ("2026-11-02", 480), 30, True)}
    rh.collect([SnapRoom("Bad", 22.0, 0.5), SnapRoom("Neu", 19.0, None)], plans, now=1000.0)
    s = rh.series("Bad", 1, now=1000.0)
    assert s.temperature == [22.0] and s.plan == [24.5] and s.valve == [50] and s.setpoint == [21.0]
    neu = rh.series("Neu", 1, now=1000.0)               # no plan read for it
    assert neu.temperature == [19.0] and neu.plan == [None] and neu.setpoint == [None]


def test_samples_from_before_the_setpoint_still_load():
    with open(rh._PATH, "w", encoding="utf-8") as handle:
        json.dump({"samples": [[1.0, {"Bad": [20.0, 21.0, 0.5]}]]}, handle)
    rh.reset()
    s = rh.series("Bad", 48, now=2.0)
    assert s.temperature == [20.0] and s.setpoint == [None]
