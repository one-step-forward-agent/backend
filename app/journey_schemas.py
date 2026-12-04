from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, UUID4, model_validator

UtmKey = Literal["utm_source", "utm_medium", "utm_campaign", "utm_group", "utm_content", "utm_term"]
CohortKey = Literal["all", "utm_source", "utm_medium", "utm_campaign", "utm_group", "utm_content", "utm_term"]
JourneySort = Literal["recent", "duration_asc", "duration_desc", "steps_asc", "steps_desc"]
PatternMode = Literal["exact", "transition", "fragment", "similar"]
UtmValue = Annotated[str, Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")]
ActionCode = Annotated[str, Field(max_length=120, pattern=r"^[a-zA-Z][a-zA-Z0-9._-]*$")]


MAX_START_ACTIONS = 256
StartActionCount = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]


class ActionCount(BaseModel):
    action: str
    count: int


class VisitSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    journey_id: UUID4
    visit_index: int = Field(ge=0, le=199)
    page: str = Field(max_length=80, pattern=r"^[A-Z][A-Za-z0-9]*$")
    route: str = Field(max_length=120, pattern=r"^(?:/|/(?:[a-z][a-z0-9-]*|:[a-zA-Z]+)(?:/(?:[a-z][a-z0-9-]*|:[a-zA-Z]+))*)$")
    entered_at: AwareDatetime
    observed_at: AwareDatetime | None = None
    active_ms: int = Field(ge=0, le=86_400_000)
    expect_authenticated: bool = False
    transition_action: ActionCode | None = None
    utm: dict[UtmKey, UtmValue] = Field(default_factory=dict)
    start_actions: dict[ActionCode, StartActionCount] = Field(default_factory=dict, max_length=MAX_START_ACTIONS)

    @model_validator(mode="after")
    def check_times(self):
        if self.start_actions and self.page != "Start":
            raise ValueError("Landing actions belong to Start visits")
        now = datetime.now(timezone.utc)
        oldest = now - timedelta(days=7)
        latest = now + timedelta(minutes=5)
        if not oldest <= self.entered_at <= latest:
            raise ValueError("Invalid visit time")
        observed = self.observed_at or (self.entered_at + timedelta(milliseconds=self.active_ms))
        if not self.entered_at <= observed <= latest:
            raise ValueError("Invalid snapshot time")
        self.observed_at = observed
        return self


class Visit(BaseModel):
    visit_index: int
    page: str
    route: str
    entered_at: datetime
    active_ms: int
    transition_action: str | None
    start_actions: list[ActionCount] = Field(default_factory=list)


class Journey(BaseModel):
    id: str
    user_id: int | None
    started_at: datetime
    ended_at: datetime
    duration_ms: int
    utm: dict[str, str]
    visits: list[Visit]


class PatternVisit(BaseModel):
    page: str
    route: str
    active_ms: int
    first_seen_at: datetime
    last_seen_at: datetime
    transition_actions: list[ActionCount]
    start_actions: list[ActionCount] = Field(default_factory=list)
    support: int


class PatternDeviation(BaseModel):
    deviation: float
    count: int


class JourneyPattern(BaseModel):
    cohort: str | None
    count: int
    users: int
    linked_users: int
    guest_journeys: int
    cohort_journeys: int
    share: float
    first_seen_at: datetime
    last_seen_at: datetime
    visits: list[PatternVisit]
    mean_deviation: float | None = None
    max_deviation: float | None = None
    deviations: list[PatternDeviation] = Field(default_factory=list)


class JourneyCoverage(BaseModel):
    first_recorded_at: datetime | None
    period_journeys: int
    period_linked_journeys: int
    period_guest_journeys: int
    period_linked_users: int
    matched_journeys: int
    matched_linked_journeys: int
    matched_guest_journeys: int
    matched_linked_users: int
    user_exists: bool | None = None
    user_total_journeys: int | None = None
    user_period_journeys: int | None = None


class JourneyAnalytics(BaseModel):
    coverage: JourneyCoverage
    pattern_mode: PatternMode
    journeys: list[Journey] = Field(default_factory=list)
    patterns: list[JourneyPattern] = Field(default_factory=list)
    patterns_truncated: bool = False
    next_cursor: str | None = None
