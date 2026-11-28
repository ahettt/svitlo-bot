"""Pure state machine turning classified posts into emergency on/off events."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from svitlo.emergency.classifier import Classification, Kind, Scope
from svitlo.emergency.feed import Post

EMERGENCY_TTL = timedelta(hours=12)


class EventKind(StrEnum):
    ON = "on"
    OFF = "off"
    UNCLEAR = "unclear"


@dataclass(frozen=True, slots=True)
class ActiveEmergency:
    started_at: datetime
    post_id: int


@dataclass(frozen=True, slots=True)
class EmergencyEvent:
    kind: EventKind
    scope: Scope
    started_at: datetime
    """When the emergency in this scope started (the opening post's time)."""
    post_id: int
    """The post that caused the event (for UNCLEAR, the opening post)."""


class EmergencyState:
    """Active emergencies per scope. Transitions are pure: no I/O, time is passed in."""

    def __init__(
        self,
        active: dict[Scope, ActiveEmergency] | None = None,
        ttl: timedelta = EMERGENCY_TTL,
    ) -> None:
        self._active: dict[Scope, ActiveEmergency] = dict(active or {})
        self._ttl = ttl

    @property
    def active(self) -> dict[Scope, ActiveEmergency]:
        return dict(self._active)

    def apply(
        self, classification: Classification, post: Post, now: datetime
    ) -> list[EmergencyEvent]:
        scope = classification.scope
        if scope is None:
            return []
        if classification.kind is Kind.EMERGENCY_ON:
            if scope in self._active or now - post.posted_at > self._ttl:
                return []
            self._active[scope] = ActiveEmergency(post.posted_at, post.id)
            return [EmergencyEvent(EventKind.ON, scope, post.posted_at, post.id)]
        if classification.kind is Kind.EMERGENCY_OFF:
            closing = list(Scope) if scope is Scope.KYIV else [scope]
            events = []
            for s in closing:
                ended = self._active.pop(s, None)
                if ended is not None:
                    events.append(EmergencyEvent(EventKind.OFF, s, ended.started_at, post.id))
            return events
        return []

    def expire(self, now: datetime) -> list[EmergencyEvent]:
        """Drop scopes active longer than the TTL, reporting them as UNCLEAR."""
        events = []
        for scope, info in list(self._active.items()):
            if now - info.started_at > self._ttl:
                del self._active[scope]
                events.append(
                    EmergencyEvent(EventKind.UNCLEAR, scope, info.started_at, info.post_id)
                )
        return events
