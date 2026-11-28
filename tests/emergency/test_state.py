from datetime import datetime, timedelta

from svitlo.emergency.classifier import Classification, Kind, Scope
from svitlo.emergency.feed import Post
from svitlo.emergency.state import EmergencyEvent, EmergencyState, EventKind
from svitlo.timeutil import KYIV

T0 = datetime(2026, 10, 13, 9, 0, tzinfo=KYIV)


def post(pid: int, at: datetime) -> Post:
    return Post(id=pid, posted_at=at, text="")


def test_on_then_repeat_on_emits_once() -> None:
    state = EmergencyState()
    on = Classification(Kind.EMERGENCY_ON, Scope.KYIV)
    events = state.apply(on, post(1, T0), T0)
    assert events == [EmergencyEvent(EventKind.ON, Scope.KYIV, T0, 1)]
    assert state.apply(on, post(2, T0 + timedelta(minutes=5)), T0) == []
    assert Scope.KYIV in state.active


def test_kyiv_off_closes_left_and_right() -> None:
    state = EmergencyState()
    state.apply(Classification(Kind.EMERGENCY_ON, Scope.LEFT), post(1, T0), T0)
    t1 = T0 + timedelta(hours=2)
    events = state.apply(Classification(Kind.EMERGENCY_OFF, Scope.KYIV), post(2, t1), t1)
    assert events == [EmergencyEvent(EventKind.OFF, Scope.LEFT, T0, 2)]
    assert state.active == {}


def test_left_off_does_not_close_right() -> None:
    state = EmergencyState()
    state.apply(Classification(Kind.EMERGENCY_ON, Scope.LEFT), post(1, T0), T0)
    state.apply(Classification(Kind.EMERGENCY_ON, Scope.RIGHT), post(2, T0), T0)
    events = state.apply(Classification(Kind.EMERGENCY_OFF, Scope.LEFT), post(3, T0), T0)
    assert [e.scope for e in events] == [Scope.LEFT]
    assert set(state.active) == {Scope.RIGHT}


def test_off_without_active_emits_nothing() -> None:
    state = EmergencyState()
    assert state.apply(Classification(Kind.EMERGENCY_OFF, Scope.KYIV), post(1, T0), T0) == []


def test_non_emergency_kinds_do_not_change_state() -> None:
    state = EmergencyState()
    for kind in (Kind.ATTACK, Kind.TOMORROW_PUBLISHED, Kind.INTRADAY, Kind.NONE):
        assert state.apply(Classification(kind, Scope.KYIV), post(1, T0), T0) == []
    assert state.apply(Classification(Kind.EMERGENCY_ON, None), post(1, T0), T0) == []
    assert state.active == {}


def test_ttl_expiry_emits_unclear() -> None:
    state = EmergencyState()
    state.apply(Classification(Kind.EMERGENCY_ON, Scope.KYIV), post(1, T0), T0)
    assert state.expire(T0 + timedelta(hours=11, minutes=59)) == []
    events = state.expire(T0 + timedelta(hours=12, minutes=1))
    assert events == [EmergencyEvent(EventKind.UNCLEAR, Scope.KYIV, T0, 1)]
    assert state.active == {}
    assert state.expire(T0 + timedelta(hours=13)) == []


def test_stale_on_post_is_ignored() -> None:
    state = EmergencyState()
    now = T0 + timedelta(hours=13)
    assert state.apply(Classification(Kind.EMERGENCY_ON, Scope.KYIV), post(1, T0), now) == []


def test_state_restores_from_active_snapshot() -> None:
    state = EmergencyState()
    state.apply(Classification(Kind.EMERGENCY_ON, Scope.RIGHT), post(7, T0), T0)
    restored = EmergencyState(state.active)
    events = restored.apply(Classification(Kind.EMERGENCY_OFF, Scope.KYIV), post(8, T0), T0)
    assert events == [EmergencyEvent(EventKind.OFF, Scope.RIGHT, T0, 8)]
