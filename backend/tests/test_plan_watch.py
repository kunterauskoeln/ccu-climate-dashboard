"""app.services.plan_watch - a thermostat in automatic mode that keeps the old setpoint."""
from datetime import datetime

import pytest
from conftest import FakeXmlRpc

from app.services import climate_schedule, profile_transfer
from app.services import plan_watch as pw
from app.services.ccu.errors import CcuUnreachable
from app.services.ccu.mapping import DeviceMap, RoomDevices

ROOM = RoomDevices(room="Wohnzimmer", wth_address="WZ", group_address=None)
MAP = DeviceMap(rooms={"Wohnzimmer": ROOM}, actuator_address=None)
# Friday plan: 18 until 08:30, 20 until 16:00, 25 until 22:30, then 18; Thursday ends with 18
PLAN = {
    "P1_ENDTIME_FRIDAY_1": 510, "P1_TEMPERATURE_FRIDAY_1": 18.0,
    "P1_ENDTIME_FRIDAY_2": 960, "P1_TEMPERATURE_FRIDAY_2": 20.0,
    "P1_ENDTIME_FRIDAY_3": 1350, "P1_TEMPERATURE_FRIDAY_3": 25.0,
    "P1_ENDTIME_FRIDAY_4": 1440, "P1_TEMPERATURE_FRIDAY_4": 18.0,
    "P1_ENDTIME_THURSDAY_1": 1440, "P1_TEMPERATURE_THURSDAY_1": 18.0,
}


def at(hour, minute=0, day=27):
    return datetime(2026, 11, day, hour, minute, tzinfo=climate_schedule.tz()).timestamp()


def xml(setpoint, mode=0, boost=False, window=0, profile=1):
    return FakeXmlRpc({
        ("WZ:1", "VALUES"): {"SET_POINT_TEMPERATURE": setpoint, "SET_POINT_MODE": mode,
                             "ACTIVE_PROFILE": profile, "BOOST_MODE": boost,
                             "WINDOW_STATE": window},
        ("WZ:1", "MASTER"): dict(PLAN),
    })


def toggles(x):
    return [values["CONTROL_MODE"] for _, _, values in x.put_calls]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    pw.reset()
    monkeypatch.delenv("PLAN_WATCH_CORRECT", raising=False)
    monkeypatch.delenv("PLAN_WATCH_GRACE_MINUTES", raising=False)
    yield
    pw.reset()


def test_reads_setpoint_plan_and_previous_block():
    p = pw.tick(xml(20.0), MAP, now=at(17, 34), sleep=lambda s: None)["Wohnzimmer"]
    assert (p.setpoint, p.plan, p.previous, p.minutes_in_block) == (20.0, 25.0, 20.0, 94)
    assert p.block_start == ("2026-11-27", 960) and p.automatic


def test_after_midnight_the_previous_block_is_yesterdays_last():
    p = pw.read_room(xml(18.0), ROOM, datetime.fromtimestamp(at(0, 30), climate_schedule.tz()))
    assert (p.plan, p.previous) == (18.0, 18.0)


def test_stuck_room_is_switched_manual_then_automatic_once():
    x = xml(20.0)
    pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)
    assert toggles(x) == [1, 0]
    assert pw.stuck_rooms() == {}                     # first the correction, no warning yet
    pw.tick(x, MAP, now=at(17, 39), sleep=lambda s: None)
    assert toggles(x) == [1, 0]                       # no second try in the same block
    assert pw.stuck_rooms() == {"Wohnzimmer": (20.0, 25.0)}


def test_a_successful_correction_clears_everything():
    x = xml(20.0)
    pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)
    x.paramsets[("WZ:1", "VALUES")]["SET_POINT_TEMPERATURE"] = 25.0
    pw.tick(x, MAP, now=at(17, 39), sleep=lambda s: None)
    assert pw.stuck_rooms() == {}


def test_a_new_block_gets_a_new_try():
    x = xml(20.0)
    pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)
    pw.tick(x, MAP, now=at(17, 39), sleep=lambda s: None)
    x.paramsets[("WZ:1", "VALUES")]["SET_POINT_TEMPERATURE"] = 25.0   # stuck in the next block
    pw.tick(x, MAP, now=at(22, 50), sleep=lambda s: None)
    assert toggles(x) == [1, 0, 1, 0]


@pytest.mark.parametrize("now, values", [
    (at(16, 10), {}),                       # block started only 10 min ago
    (at(17, 34), {"mode": 1}),              # manual mode
    (at(17, 34), {"boost": True}),
    (at(17, 34), {"window": 1}),
    (at(17, 34), {"setpoint": 22.5}),       # turned by hand to some other value
    (at(17, 34), {"setpoint": 25.0}),       # follows the plan
])
def test_left_alone(now, values):
    x = xml(**{"setpoint": 20.0, **values})
    pw.tick(x, MAP, now=now, sleep=lambda s: None)
    assert toggles(x) == [] and pw.stuck_rooms() == {}


def test_nothing_happens_while_a_transfer_runs(monkeypatch):
    monkeypatch.setattr(profile_transfer, "is_running", lambda: True)
    x = xml(20.0)
    pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)
    assert toggles(x) == [] and pw.stuck_rooms() == {}


def test_correction_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PLAN_WATCH_CORRECT", "0")
    x = xml(20.0)
    pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)
    assert toggles(x) == [] and pw.stuck_rooms() == {"Wohnzimmer": (20.0, 25.0)}


def test_grace_is_configurable(monkeypatch):
    monkeypatch.setenv("PLAN_WATCH_GRACE_MINUTES", "5")
    x = xml(20.0)
    pw.tick(x, MAP, now=at(16, 6), sleep=lambda s: None)
    assert toggles(x) == [1, 0]


def test_a_failed_correction_warns_at_once():
    x = xml(20.0)

    def broken(address, key, values):
        raise CcuUnreachable("down")
    x.put_paramset = broken
    pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)
    assert pw.stuck_rooms() == {"Wohnzimmer": (20.0, 25.0)}


def test_unreadable_room_is_not_stuck():
    x = xml(20.0)

    def broken(address, key="VALUES"):
        raise CcuUnreachable("down")
    x.get_paramset = broken
    p = pw.tick(x, MAP, now=at(17, 34), sleep=lambda s: None)["Wohnzimmer"]
    assert p.setpoint is None and p.plan is None and pw.stuck_rooms() == {}
