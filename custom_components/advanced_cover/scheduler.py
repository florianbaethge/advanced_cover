"""Day plan computation, trigger timers and the re-arm state machine.

Design (plan §3/§4):
- The full day plan (including random offsets) is computed at midnight,
  on startup and after configuration changes. Random offsets are seeded
  with ``date + scenario id`` so the plan is stable across restarts.
- Conditions are checked at fire time only. If they fail and the scenario
  has a retry window, the assignment goes to *armed*: the scheduler
  subscribes to exactly the external entities of the failed conditions and
  re-evaluates the complete condition list on every change until the
  window expires. Each assignment executes at most once per day.
- Cover-position conditions never re-arm (no listener on the own cover).
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import (
    CALLBACK_TYPE,
    CoreState,
    Event,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
)
from homeassistant.helpers.sun import get_astral_event_date, get_astral_location
from homeassistant.util import dt as dt_util

from .capabilities import resolve_contact_state
from .const import (
    RANDOM_DIRECTION_AFTER,
    RANDOM_DIRECTION_BEFORE,
    RESULT_ARMED,
    RESULT_BLOCKED_SAFETY,
    RESULT_EXECUTED,
    RESULT_EXPIRED,
    RESULT_SKIPPED,
    RESULT_UNAVAILABLE,
    RUN_STATE_ARMED,
    RUN_STATE_DONE,
    RUN_STATE_EXPIRED,
    RUN_STATE_IDLE,
    SAFETY_MODE_CLAMP,
    SAFETY_MODE_IGNORE,
    SUN_ENTITY_ID,
    SUN_EVENT_SOLAR_NOON,
    TRIGGER_FIXED_TIME,
    TRIGGER_SUN_AZIMUTH,
    TRIGGER_SUN_ELEVATION,
    UNCONFIRMED_WATCH_SECONDS,
    WEEKDAYS,
)
from .engine import CoverContext, SunContext, evaluate_conditions, safety_would_block
from .executor import (
    CoverExecutor,
    ExecutionOutcome,
    current_cover_position,
    unconfirmed_move_reached,
    unconfirmed_reached_reason,
)
from .models import Assignment, CoverAction, CoverItem, Scenario, Trigger
from .sun_math import azimuth_crossing, elevation_crossing, make_angle_funcs

if TYPE_CHECKING:
    from collections.abc import Callable

    from .coordinator import AdvancedCoverCoordinator

_LOGGER = logging.getLogger(__name__)

# Astral event name used by homeassistant.helpers.sun for solar noon.
_ASTRAL_EVENTS = {SUN_EVENT_SOLAR_NOON: "noon"}


def deterministic_random_offset_min(
    day: date, scenario_id: str, window_min: int, direction: str
) -> float:
    """Random offset in minutes, rolled once per day per scenario.

    Seeded with date + scenario id: restarts and plan rebuilds never move
    the planned time, and the "next action" display stays stable.
    """
    if window_min <= 0:
        return 0.0
    rnd = random.Random(f"{day.isoformat()}:{scenario_id}")
    if direction == RANDOM_DIRECTION_AFTER:
        return rnd.uniform(0, window_min)
    if direction == RANDOM_DIRECTION_BEFORE:
        return -rnd.uniform(0, window_min)
    return rnd.uniform(-window_min, window_min)


def parse_hh_mm(value: str) -> tuple[int, int] | None:
    """Parse "HH:MM" (or "HH:MM:SS"); return (hour, minute) or ``None``."""
    parts = value.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def compute_occurrence_times(
    scenario: Scenario,
    day: date,
    tz: Any,
    sun_resolver: Callable[[str, date], datetime | None],
    position_resolver: Callable[[Trigger, date], datetime | None] | None = None,
) -> tuple[datetime, datetime] | None:
    """Return (base time, planned time incl. random) for ``day``, or ``None``.

    ``None`` means the scenario has no valid occurrence that day (bad time
    string, sun event unavailable, sun never reaching the configured
    azimuth/elevation that day).
    """
    trigger = scenario.trigger
    if trigger.type == TRIGGER_FIXED_TIME:
        parsed = parse_hh_mm(trigger.time_local)
        if parsed is None:
            return None
        hour, minute = parsed
        base = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    elif trigger.type in (TRIGGER_SUN_AZIMUTH, TRIGGER_SUN_ELEVATION):
        if position_resolver is None:
            return None
        sun_time = position_resolver(trigger, day)
        if sun_time is None:
            return None
        base = sun_time + timedelta(minutes=trigger.offset_min)
    else:
        sun_time = sun_resolver(trigger.sun_event, day)
        if sun_time is None:
            return None
        base = sun_time + timedelta(minutes=trigger.offset_min)

    offset = deterministic_random_offset_min(
        day, scenario.id, scenario.random_window_min, scenario.random_direction
    )
    planned = base + timedelta(minutes=offset)
    return base, planned


# Minimum open window after the LAST cover's crossing for a relative
# azimuth trigger. Without it a retry window of 0 would close the occurrence
# right after the earliest cover fires and the later covers could never run.
RELATIVE_GRACE_MIN: Final = 15

# How long after its end an open-window delay that a restart interrupted is
# still caught up. A longer outage lets the run expire like any missed one.
HOLD_CATCH_UP_GRACE_MIN: Final = 15

# (hold_until, hold_done) of an open-window delay, keyed by (scenario, cover).
HoldState = tuple[datetime | None, bool]


def compute_relative_occurrence(
    scenario: Scenario,
    day: date,
    cover_azimuths: dict[str, int | None],
    crossing_resolver: Callable[[float], datetime | None],
) -> tuple[datetime, datetime, datetime, dict[str, datetime]] | None:
    """Per-cover fire times for a facade-relative azimuth trigger.

    Returns ``(base, planned, retry_until, fire_at per cover)`` or ``None``
    when no assigned cover has a (visible) crossing today. ``base`` is the
    earliest cover's crossing; the daily random offset shifts every cover's
    time by the same amount so the spread between facades is preserved.
    Covers without a facade azimuth or without a crossing are simply absent
    from the map — the evaluation path skips them with a clear reason.
    """
    trigger = scenario.trigger
    raw: dict[str, datetime] = {}
    for cover_id, azimuth in cover_azimuths.items():
        if azimuth is None:
            continue
        target = (azimuth + trigger.azimuth_offset_deg) % 360
        when = crossing_resolver(target)
        if when is not None:
            raw[cover_id] = when + timedelta(minutes=trigger.offset_min)
    if not raw:
        return None
    base = min(raw.values())
    shift = timedelta(
        minutes=deterministic_random_offset_min(
            day, scenario.id, scenario.random_window_min, scenario.random_direction
        )
    )
    fire_ats = {cover_id: when + shift for cover_id, when in raw.items()}
    planned = base + shift
    retry_until = max(fire_ats.values()) + timedelta(
        minutes=max(scenario.retry_window_min, RELATIVE_GRACE_MIN)
    )
    return base, planned, retry_until, fire_ats


def _is_terminal(run: AssignmentRun) -> bool:
    """Return whether a run has a final outcome for today (executed/skipped/…)."""
    return run.status in (RUN_STATE_DONE, RUN_STATE_EXPIRED)


def apply_carryover(
    occ: Occurrence,
    prev_runs: dict[tuple[str, str], AssignmentRun],
    prev_fired: bool,
) -> None:
    """Restore today's already-decided outcomes onto a freshly rebuilt occurrence.

    A plan rebuild (triggered by any config save) recreates every run in the
    idle state. To keep the Today view truthful, this copies the final
    status/result/reason of runs that had already reached a terminal outcome
    earlier today. Runs that were still armed or pending are intentionally left
    idle so the catch-up logic can re-arm or re-fire them.

    ``prev_runs`` is keyed by ``(scenario_id, cover_item_id)``. The occurrence is
    marked ``fired`` only when it had fired before *and* every run is now
    terminal, so a fully-decided scenario is not re-scheduled — while one with a
    newly added cover or a still-armed run stays open.
    """
    for run in occ.runs.values():
        prev = prev_runs.get((occ.scenario_id, run.cover_item_id))
        if prev is not None and _is_terminal(prev):
            run.status = prev.status
            run.result = prev.result
            run.reason = prev.reason
    if prev_fired and occ.runs and all(_is_terminal(r) for r in occ.runs.values()):
        occ.fired = True


def apply_hold_carryover(
    occ: Occurrence, prev_holds: dict[tuple[str, str], HoldState]
) -> None:
    """Continue running open-window delays on a freshly rebuilt occurrence.

    After a config save or restart a delay goes on where it was instead of
    starting over or being lost.
    """
    for run in occ.runs.values():
        hold = prev_holds.get((occ.scenario_id, run.cover_item_id))
        if hold is not None and not _is_terminal(run):
            run.hold_until, run.hold_done = hold


@dataclass
class AssignmentRun:
    """Daily state of one (scenario, cover) assignment."""

    cover_item_id: str
    cover_name: str
    target_position: int
    target_tilt: int | None = None
    area_id: str | None = None
    status: str = RUN_STATE_IDLE
    result: str | None = None
    reason: str | None = None
    armed_until: datetime | None = None
    # Facade-relative azimuth triggers: this cover's own fire time.
    fire_at: datetime | None = None
    # Armed because the safety rule blocked the move (window open). When the
    # retry window then runs out, the run keeps its "blocked_safety" outcome
    # instead of degrading to a generic "expired".
    safety_blocked: bool = False
    # Armed because the safety rule clamped the move to the ventilation
    # position: the cover did move, just not to the target. ``clamped_result``
    # is the outcome of that partial move, restored when the window expires.
    safety_clamped: bool = False
    clamped_result: str | None = None
    clamped_reason: str | None = None
    # Open-window delay: the safety rule would clamp or ignore this closing
    # move, so it waits until ``hold_until`` for the window to be shut.
    # ``hold_done`` marks a delay that ran out — a run waits at most once.
    hold_until: datetime | None = None
    hold_done: bool = False
    rearm_entity_ids: set[str] = field(default_factory=set)
    unsub_listener: CALLBACK_TYPE | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the WebSocket API / sensor attributes."""
        return {
            "cover_item_id": self.cover_item_id,
            "cover_name": self.cover_name,
            "target_position": self.target_position,
            "target_tilt": self.target_tilt,
            "area_id": self.area_id,
            "status": self.status,
            "result": self.result,
            "reason": self.reason,
            "armed_until": (self.armed_until.isoformat() if self.armed_until else None),
            "fire_at": (self.fire_at.isoformat() if self.fire_at else None),
            "hold_until": (self.hold_until.isoformat() if self.hold_until else None),
            "waiting_for": sorted(self.rearm_entity_ids),
        }


@dataclass
class Occurrence:
    """One planned scenario firing for today."""

    scenario_id: str
    scenario_name: str
    base_at: datetime
    planned_at: datetime
    random_offset_min: float
    retry_until: datetime | None
    fired: bool = False
    runs: dict[str, AssignmentRun] = field(default_factory=dict)
    unsub_expiry: CALLBACK_TYPE | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the WebSocket API."""
        return {
            "scenario_id": self.scenario_id,
            "scenario_name": self.scenario_name,
            "base_at": self.base_at.isoformat(),
            "planned_at": self.planned_at.isoformat(),
            "random_offset_min": round(self.random_offset_min, 1),
            "retry_until": self.retry_until.isoformat() if self.retry_until else None,
            "fired": self.fired,
            "assignments": [r.to_dict() for r in self.runs.values()],
        }


class AdvancedCoverScheduler:
    """Own the day plan, trigger timers and re-arm listeners."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: AdvancedCoverCoordinator,
        executor: CoverExecutor,
    ) -> None:
        """Initialize scheduler."""
        self.hass = hass
        self.coordinator = coordinator
        self.executor = executor
        self._plan: list[Occurrence] = []
        self._plan_date: date | None = None
        self._timer_unsub: CALLBACK_TYPE | None = None
        self._midnight_unsub: CALLBACK_TYPE | None = None
        self._started_unsub: CALLBACK_TYPE | None = None
        self._lock = asyncio.Lock()
        self._shutdown = False
        # Cancel callbacks of the watches on unacknowledged moves.
        self._unconfirmed_watches: set[CALLBACK_TYPE] = set()
        # (day, result) of the last first_occurrence_on() call.
        self._first_occurrence_cache: tuple[date, dict[str, Any] | None] | None = None

    # ------------------------------------------------------------- lifecycle

    async def async_setup(self) -> None:
        """Build today's plan (with restart catch-up) and start timers."""
        if self.hass.state is CoreState.running:
            await self.async_rebuild_plan()
        else:
            # During HA startup other integrations may not have added their
            # entities yet; firing catch-up now would report every cover as
            # unavailable. Build the plan for display only and defer the
            # catch-up until HA has fully started.
            await self.async_rebuild_plan(catch_up=False)

            async def _on_started(_event: Event) -> None:
                self._started_unsub = None
                if self._shutdown:
                    return
                await self.async_rebuild_plan()

            self._started_unsub = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, _on_started
            )
        self._schedule_midnight_rollover()

    async def async_shutdown(self) -> None:
        """Cancel all timers and listeners."""
        self._shutdown = True
        self._cancel_timer()
        if self._midnight_unsub:
            self._midnight_unsub()
            self._midnight_unsub = None
        if self._started_unsub:
            self._started_unsub()
            self._started_unsub = None
        for cancel in list(self._unconfirmed_watches):
            cancel()
        self._teardown_plan()

    def _persisted_carryover(
        self, today: date
    ) -> tuple[
        dict[tuple[str, str], AssignmentRun],
        dict[str, bool],
        dict[tuple[str, str], HoldState],
    ]:
        """Rebuild carryover inputs from the persisted runtime snapshot.

        Only terminal outcomes and open-window delays are restored (armed runs
        re-arm through the normal catch-up path). A snapshot from another day
        yields nothing.
        """
        data = self.coordinator.runtime_data_for(today)
        if not data:
            return {}, {}, {}
        runs: dict[tuple[str, str], AssignmentRun] = {}
        for raw in data.get("runs") or []:
            if not isinstance(raw, dict):
                continue
            scenario_id = str(raw.get("scenario_id") or "")
            cover_item_id = str(raw.get("cover_item_id") or "")
            if not scenario_id or not cover_item_id:
                continue
            stub = AssignmentRun(
                cover_item_id=cover_item_id,
                cover_name="",
                target_position=0,
                status=str(raw.get("status") or ""),
                result=raw.get("result"),
                reason=raw.get("reason"),
            )
            if _is_terminal(stub):
                runs[(scenario_id, cover_item_id)] = stub
        fired = {str(sid): bool(f) for sid, f in (data.get("fired") or {}).items()}
        holds: dict[tuple[str, str], HoldState] = {}
        for raw in data.get("holds") or []:
            if not isinstance(raw, dict):
                continue
            key = (
                str(raw.get("scenario_id") or ""),
                str(raw.get("cover_item_id") or ""),
            )
            if not all(key):
                continue
            until = dt_util.parse_datetime(str(raw.get("until") or ""))
            holds[key] = (until, bool(raw.get("done")))
        return runs, fired, holds

    def _carryover_inputs(
        self, today: date
    ) -> tuple[
        dict[tuple[str, str], AssignmentRun],
        dict[str, bool],
        dict[tuple[str, str], HoldState],
    ]:
        """Collect what a plan rebuild carries over: outcomes, fired, delays."""
        if self._plan_date is None:
            # First build after a restart: restore today's already-decided
            # outcomes from the runtime store so the day's history survives
            # and open retry windows can re-arm instead of expiring.
            return self._persisted_carryover(today)
        # Snapshot today's already-decided runs before tearing the plan
        # down, so a mid-day config save does not wipe the outcome history.
        # Outcomes never carry across days: at the midnight rollover (or a
        # rebuild after a date change) the previous plan belongs to
        # yesterday and every scenario must start fresh.
        if self._plan_date != today:
            return {}, {}, {}
        return (
            self._snapshot_terminal_runs(),
            {occ.scenario_id: occ.fired for occ in self._plan},
            self._snapshot_holds(),
        )

    def _snapshot_holds(self) -> dict[tuple[str, str], HoldState]:
        """Capture the open-window delays of still-armed runs."""
        return {
            (occ.scenario_id, run.cover_item_id): (run.hold_until, run.hold_done)
            for occ in self._plan
            for run in occ.runs.values()
            if run.status == RUN_STATE_ARMED
            and (run.hold_until is not None or run.hold_done)
        }

    def _snapshot_terminal_runs(self) -> dict[tuple[str, str], AssignmentRun]:
        """Capture runs that reached a final outcome, keyed by (scenario, cover).

        Used to preserve today's decided outcomes across a plan rebuild so a
        mid-day config save does not reset them to "skipped".
        """
        return {
            (occ.scenario_id, run.cover_item_id): run
            for occ in self._plan
            for run in occ.runs.values()
            if _is_terminal(run)
        }

    def _teardown_plan(self) -> None:
        """Release all per-occurrence listeners/timers."""
        # A rebuild follows a config change or a new day; either way what
        # another day starts with has to be worked out afresh.
        self._first_occurrence_cache = None
        for occ in self._plan:
            if occ.unsub_expiry:
                occ.unsub_expiry()
                occ.unsub_expiry = None
            for run in occ.runs.values():
                self._disarm(run)

    def _cancel_timer(self) -> None:
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None

    def _schedule_midnight_rollover(self) -> None:
        """Rebuild the plan at the next local midnight."""
        if self._midnight_unsub:
            self._midnight_unsub()
        next_midnight = dt_util.start_of_local_day() + timedelta(days=1)

        async def _on_midnight(_now: datetime) -> None:
            self._midnight_unsub = None
            if self._shutdown:
                return
            await self.async_rebuild_plan()
            self._schedule_midnight_rollover()

        self._midnight_unsub = async_track_point_in_time(
            self.hass, _on_midnight, next_midnight
        )

    # ------------------------------------------------------------ plan build

    def _sun_resolver(self, event: str, day: date) -> datetime | None:
        """Resolve a sun event to a local datetime for ``day``."""
        astral_event = _ASTRAL_EVENTS.get(event, event)
        when = get_astral_event_date(self.hass, astral_event, day)
        return dt_util.as_local(when) if when else None

    def azimuth_crossing_local(self, target_deg: float, day: date) -> datetime | None:
        """First visible crossing of ``target_deg`` on ``day`` (local time)."""
        location, _elevation = get_astral_location(self.hass)
        azimuth_at, elevation_at = make_angle_funcs(location.observer)
        tz = dt_util.get_default_time_zone()
        start = datetime(day.year, day.month, day.day, tzinfo=tz)
        end = start + timedelta(days=1)
        return azimuth_crossing(azimuth_at, start, end, target_deg, elevation_at)

    def _position_resolver(self, trigger: Trigger, day: date) -> datetime | None:
        """Resolve a sun-position trigger to a local datetime for ``day``.

        Uses the numeric solver (no monotonicity assumption), so it works on
        both hemispheres, in the tropics and at polar latitudes. ``None``
        means the sun never crosses the configured angle that day.
        """
        if trigger.type == TRIGGER_SUN_AZIMUTH:
            return self.azimuth_crossing_local(float(trigger.azimuth_deg), day)
        location, _elevation = get_astral_location(self.hass)
        _azimuth_at, elevation_at = make_angle_funcs(location.observer)
        tz = dt_util.get_default_time_zone()
        start = datetime(day.year, day.month, day.day, tzinfo=tz)
        end = start + timedelta(days=1)
        return elevation_crossing(
            elevation_at, start, end, trigger.elevation_deg, trigger.elevation_dir
        )

    def resolve_trigger_base(self, trigger: Trigger, day: date) -> datetime | None:
        """Return the base time (no random offset) a trigger resolves to on ``day``.

        Used by the panel's live preview so editor and scheduler can never
        disagree about the computed time.
        """
        if trigger.type == TRIGGER_FIXED_TIME:
            parsed = parse_hh_mm(trigger.time_local)
            if parsed is None:
                return None
            hour, minute = parsed
            tz = dt_util.get_default_time_zone()
            return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        if trigger.type in (TRIGGER_SUN_AZIMUTH, TRIGGER_SUN_ELEVATION):
            base = self._position_resolver(trigger, day)
        else:
            base = self._sun_resolver(trigger.sun_event, day)
        if base is None:
            return None
        return base + timedelta(minutes=trigger.offset_min)

    def _sun_context(self) -> SunContext:
        """Live sun position snapshot for the condition engine."""
        state = self.hass.states.get(SUN_ENTITY_ID)
        if state is None:
            return SunContext()

        def _num(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        return SunContext(
            azimuth=_num(state.attributes.get("azimuth")),
            elevation=_num(state.attributes.get("elevation")),
        )

    async def async_rebuild_plan(self, *, catch_up: bool = True) -> None:
        """Recompute today's plan; catch up occurrences with open retry windows."""
        async with self._lock:
            self._cancel_timer()
            now = dt_util.now()
            today = now.date()
            prev_runs, prev_fired, prev_holds = self._carryover_inputs(today)
            self._teardown_plan()

            data = self.coordinator.data_model
            tz = dt_util.get_default_time_zone()
            weekday = WEEKDAYS[today.weekday()]

            plan: list[Occurrence] = []
            for scenario in data.scenarios:
                if (
                    not scenario.enabled
                    or weekday not in scenario.weekdays
                    or not scenario.active_on(today)
                ):
                    continue
                fire_ats: dict[str, datetime] = {}
                if (
                    scenario.trigger.type == TRIGGER_SUN_AZIMUTH
                    and scenario.trigger.az_relative
                ):
                    cover_azimuths = {
                        a.cover_item_id: cover.azimuth
                        for a in scenario.assignments
                        if (cover := data.covers.get(a.cover_item_id)) is not None
                    }
                    rel = compute_relative_occurrence(
                        scenario,
                        today,
                        cover_azimuths,
                        lambda target: self.azimuth_crossing_local(target, today),
                    )
                    if rel is None:
                        _LOGGER.warning(
                            "Scenario '%s' has no cover with a visible facade "
                            "crossing today; skipped",
                            scenario.name,
                        )
                        continue
                    base_at, planned_at, retry_until, fire_ats = rel
                else:
                    times = compute_occurrence_times(
                        scenario, today, tz, self._sun_resolver, self._position_resolver
                    )
                    if times is None:
                        _LOGGER.warning(
                            "Scenario '%s' has no valid trigger time today; skipped",
                            scenario.name,
                        )
                        continue
                    base_at, planned_at = times
                    retry_until = (
                        planned_at + timedelta(minutes=scenario.retry_window_min)
                        if scenario.retry_window_min > 0
                        else None
                    )
                occ = Occurrence(
                    scenario_id=scenario.id,
                    scenario_name=scenario.name,
                    base_at=base_at,
                    planned_at=planned_at,
                    random_offset_min=(planned_at - base_at).total_seconds() / 60,
                    retry_until=retry_until,
                )
                for assignment in scenario.assignments:
                    cover = data.covers.get(assignment.cover_item_id)
                    if cover is None:
                        continue
                    action = assignment.resolved_action(scenario.action)
                    occ.runs[assignment.cover_item_id] = AssignmentRun(
                        cover_item_id=assignment.cover_item_id,
                        cover_name=cover.name,
                        target_position=action.position,
                        target_tilt=action.tilt_position,
                        area_id=cover.area_id,
                        fire_at=fire_ats.get(assignment.cover_item_id),
                    )
                # Restore outcomes already decided earlier today, so a config
                # save neither re-fires nor loses them.
                apply_carryover(occ, prev_runs, prev_fired.get(scenario.id, False))
                apply_hold_carryover(occ, prev_holds)
                plan.append(occ)

            # Priority = scenario order in the panel; used for deterministic
            # ordering of same-time occurrences.
            priority = {s.id: i for i, s in enumerate(data.scenarios)}
            plan.sort(key=lambda o: (o.planned_at, priority.get(o.scenario_id, 999)))
            self._log_same_minute_conflicts(plan)

            self._plan = plan
            self._plan_date = today
            self.coordinator.set_day_plan(plan, today)

            # Restart / rebuild catch-up: fire missed occurrences whose retry
            # window is still open; expire the rest. Skipped while HA is still
            # starting up (see async_setup) — the post-startup rebuild does it.
            due_now = self._catch_up_missed(plan, now) if catch_up else []

        await self._async_fire_due(due_now)
        await self._async_schedule_next_timer()
        self.coordinator.notify_plan_changed()

    @staticmethod
    def _catch_up_missed(plan: list[Occurrence], now: datetime) -> list[Occurrence]:
        """Split missed occurrences: due (open retry window) vs. expired."""
        due_now: list[Occurrence] = []
        hold_grace = timedelta(minutes=HOLD_CATCH_UP_GRACE_MIN)
        for occ in plan:
            if occ.planned_at > now:
                continue
            holding = any(
                run.hold_until is not None and run.hold_until + hold_grace > now
                for run in occ.runs.values()
                if not _is_terminal(run)
            )
            if (occ.retry_until and occ.retry_until > now) or holding:
                due_now.append(occ)
            else:
                occ.fired = True
                for run in occ.runs.values():
                    if _is_terminal(run):
                        continue  # already decided earlier today
                    run.status = RUN_STATE_EXPIRED
                    run.result = RESULT_EXPIRED
                    run.reason = "trigger time already passed"
        return due_now

    def _log_same_minute_conflicts(self, plan: list[Occurrence]) -> None:
        """Log when two scenarios target the same cover in the same minute."""
        seen: dict[tuple[str, str], str] = {}
        for occ in plan:
            minute = occ.planned_at.strftime("%H:%M")
            for cover_id in occ.runs:
                key = (minute, cover_id)
                if key in seen:
                    _LOGGER.warning(
                        "Scenarios '%s' and '%s' both target cover %s at %s; "
                        "executing in panel order",
                        seen[key],
                        occ.scenario_name,
                        occ.runs[cover_id].cover_name,
                        minute,
                    )
                else:
                    seen[key] = occ.scenario_name
        # (drag order in the panel defines who wins the race)

    # ---------------------------------------------------------------- timers

    def _pending_run_times(self, now: datetime) -> list[datetime]:
        """Future per-cover times of armed runs: own fire time or delay end."""
        return [
            when
            for occ in self._plan
            if occ.fired
            for run in occ.runs.values()
            if run.status == RUN_STATE_ARMED
            for when in (run.fire_at, run.hold_until)
            if when is not None and when > now
        ]

    async def _async_schedule_next_timer(self) -> None:
        """Arm one timer for the earliest unfired occurrence or pending run."""
        self._cancel_timer()
        now = dt_util.now()
        candidates = [
            o.planned_at for o in self._plan if not o.fired and o.planned_at > now
        ]
        candidates.extend(self._pending_run_times(now))
        if not candidates:
            return
        when = min(candidates)

        async def _on_fire(_now: datetime) -> None:
            self._timer_unsub = None
            if self._shutdown:
                return
            fire_now = dt_util.now()
            due = [
                o
                for o in self._plan
                if not o.fired and o.planned_at <= fire_now + timedelta(seconds=1)
            ]
            await self._async_fire_due(due)
            await self._async_fire_due_runs(fire_now)
            await self._async_schedule_next_timer()
            self.coordinator.notify_plan_changed()

        self._timer_unsub = async_track_point_in_time(
            self.hass, _on_fire, dt_util.as_utc(when)
        )

    async def _async_fire_due_runs(self, now: datetime) -> None:
        """Re-evaluate armed runs whose own fire time has been reached."""
        async with self._lock:
            for occ in self._plan:
                if not occ.fired:
                    continue
                for run in occ.runs.values():
                    if run.status != RUN_STATE_ARMED:
                        continue
                    due = [
                        when
                        for when in (run.fire_at, run.hold_until)
                        if when is not None and when <= now + timedelta(seconds=1)
                    ]
                    if due:
                        await self._async_evaluate_run(occ, run, first_fire=False)

    # ------------------------------------------------------------- execution

    def _get_state(self, entity_id: str) -> str | None:
        """State-machine accessor for the pure engine."""
        state = self.hass.states.get(entity_id)
        return state.state if state else None

    def _cover_context(self, cover: CoverItem) -> CoverContext:
        """Build the engine's cover snapshot."""
        position = current_cover_position(self.hass.states.get(cover.cover_entity_id))
        contact = resolve_contact_state(
            self._get_state(cover.contact_entity_id)
            if cover.contact_entity_id
            else None,
            cover.contact_state_map,
        )
        return CoverContext(
            position=position,
            contact=contact,
            contact_entity_id=cover.contact_entity_id,
            azimuth=cover.azimuth,
        )

    def _scenario_and_assignment(
        self, occ: Occurrence, cover_item_id: str
    ) -> tuple[Scenario, Assignment] | None:
        """Look up current scenario + assignment for an occurrence run."""
        scenario = self.coordinator.data_model.scenario_by_id(occ.scenario_id)
        if scenario is None:
            return None
        assignment = next(
            (a for a in scenario.assignments if a.cover_item_id == cover_item_id),
            None,
        )
        if assignment is None:
            return None
        return scenario, assignment

    async def _async_fire_due(self, occurrences: list[Occurrence]) -> None:
        """Fire due occurrences under the lock, in plan (priority) order."""
        if not occurrences:
            return
        async with self._lock:
            for occ in occurrences:
                if occ.fired:
                    continue
                occ.fired = True
                for run in occ.runs.values():
                    await self._async_evaluate_run(occ, run, first_fire=True)
                self._ensure_expiry_timer(occ)
        self.coordinator.notify_plan_changed()

    async def _async_evaluate_run(
        self, occ: Occurrence, run: AssignmentRun, *, first_fire: bool
    ) -> None:
        """Evaluate one assignment; execute, arm or finish it."""
        if _is_terminal(run):
            return
        # Re-decided from scratch below; only the safety paths re-set these.
        run.safety_blocked = False
        run.safety_clamped = False
        run.clamped_result = None
        run.clamped_reason = None
        looked_up = self._scenario_and_assignment(occ, run.cover_item_id)
        if looked_up is None:
            self._finish_run(occ, run, RESULT_SKIPPED, "scenario or assignment removed")
            return
        scenario, assignment = looked_up
        cover = self.coordinator.cover_by_id(run.cover_item_id)
        if cover is None:
            self._finish_run(occ, run, RESULT_SKIPPED, "cover removed")
            return
        if not self.coordinator.data_model.config.enabled:
            self._finish_run(occ, run, RESULT_SKIPPED, "master switch is off")
            return
        if not cover.enabled:
            self._finish_run(occ, run, RESULT_SKIPPED, "cover automation is off")
            return

        if (
            scenario.trigger.type == TRIGGER_SUN_AZIMUTH
            and scenario.trigger.az_relative
        ):
            if cover.azimuth is None:
                self._finish_run(
                    occ, run, RESULT_SKIPPED, "no facade direction configured"
                )
                return
            if run.fire_at is None:
                self._finish_run(
                    occ, run, RESULT_SKIPPED, "sun does not reach this facade today"
                )
                return
            if dt_util.now() < run.fire_at:
                # Not this cover's turn yet: stay armed. The per-run timer in
                # _async_schedule_next_timer fires it precisely; sun.sun
                # updates re-check it as a belt-and-braces fallback.
                reason = "waiting for the sun to reach the facade direction"
                self._arm_run(occ, run, {SUN_ENTITY_ID}, reason)
                if first_fire:
                    self._log_run(occ, run, RESULT_ARMED, reason)
                return

        conditions = [*scenario.conditions, *assignment.extra_conditions]
        evaluation = evaluate_conditions(
            conditions, self._get_state, self._cover_context(cover), self._sun_context()
        )

        if evaluation.passed:
            action = assignment.resolved_action(scenario.action)
            self._supersede_older_holds(occ, run)
            if self._hold_for_open_window(
                occ, run, cover, action, first_fire=first_fire
            ):
                return
            self._disarm(run)
            outcome = await self.executor.async_execute(cover, action)
            if self._arm_for_retryable_outcome(
                occ, run, cover, outcome, first_fire=first_fire
            ):
                return
            self._finish_run(occ, run, outcome.result, outcome.reason)
            self._watch_unconfirmed_run(occ.scenario_id, run.cover_item_id, outcome)
            return

        # The delay only covers a move that is ready to run.
        run.hold_until = None
        reason = "; ".join(evaluation.failed_reasons)
        now = dt_util.now()
        can_arm = (
            occ.retry_until is not None
            and now < occ.retry_until
            and bool(evaluation.rearm_entity_ids)
        )
        if can_arm:
            self._arm_run(occ, run, evaluation.rearm_entity_ids, reason)
            if first_fire:
                self._log_run(occ, run, RESULT_ARMED, reason)
            return

        if occ.retry_until is not None and now < occ.retry_until and not first_fire:
            # Still inside the window but nothing external left to wait for
            # (e.g. only a cover_position condition fails): stay armed on the
            # current listener set, but do not extend it.
            run.reason = reason
            return

        self._finish_run(occ, run, RESULT_SKIPPED, reason)

    def _open_window_mode(self, cover: CoverItem, action: CoverAction) -> str | None:
        """Safety mode that would act on this move right now, or ``None``.

        ``None`` means the safety rule stays out of it: no contact sensor,
        the window is shut, or the move does not close below the
        ventilation position. Mirrors the executor's own check.
        """
        if not cover.contact_entity_id:
            return None
        ctx = self._cover_context(cover)
        if not safety_would_block(
            contact=ctx.contact,
            block_when_tilted=cover.safety.block_when_tilted,
            ventilation_position=cover.safety.ventilation_position,
            target_position=action.position,
            current_position=ctx.position,
        ):
            return None
        return action.safety_override or cover.safety.mode

    def _hold_for_open_window(
        self,
        occ: Occurrence,
        run: AssignmentRun,
        cover: CoverItem,
        action: CoverAction,
        *,
        first_fire: bool,
    ) -> bool:
        """Delay a clamped/ignored closing move while the window is open.

        Someone airing the room gets ``safety_delay_min`` minutes to shut the
        window: shutting it closes the cover normally right away, otherwise
        the move runs as configured once the delay is over. Returns whether
        the run is (still) waiting.
        """
        delay = action.safety_delay_min or 0
        mode = self._open_window_mode(cover, action) if delay > 0 else None
        if (
            run.hold_done
            or cover.contact_entity_id is None
            or mode not in (SAFETY_MODE_CLAMP, SAFETY_MODE_IGNORE)
        ):
            # Window shut, no delay, or "block" (which waits by itself).
            run.hold_until = None
            return False
        now = dt_util.now()
        started = run.hold_until is None
        if run.hold_until is None:
            run.hold_until = now + timedelta(minutes=delay)
        elif now + timedelta(seconds=1) >= run.hold_until:
            run.hold_until = None
            run.hold_done = True
            return False
        until_local = dt_util.as_local(run.hold_until).strftime("%H:%M")
        target = "to the ventilation position" if mode == SAFETY_MODE_CLAMP else "fully"
        reason = f"window open: waits until {until_local}, then closes {target}"
        self._arm_run(occ, run, {cover.contact_entity_id}, reason)
        run.armed_until = run.hold_until
        if started:
            self._log_run(occ, run, RESULT_ARMED, reason)
        return True

    def _supersede_older_holds(self, occ: Occurrence, run: AssignmentRun) -> None:
        """End older open-window delays once a newer scenario moves this cover.

        Otherwise the older, delayed move would run after the newer one and
        undo it.
        """
        for other in self._plan:
            if other is occ:
                break
            older = other.runs.get(run.cover_item_id)
            if (
                older is not None
                and older.status == RUN_STATE_ARMED
                and older.hold_until is not None
            ):
                older.hold_until = None
                self._finish_run(
                    other,
                    older,
                    RESULT_SKIPPED,
                    f"superseded by scenario '{occ.scenario_name}'",
                )

    def _arm_for_retryable_outcome(
        self,
        occ: Occurrence,
        run: AssignmentRun,
        cover: CoverItem,
        outcome: ExecutionOutcome,
        *,
        first_fire: bool,
    ) -> bool:
        """Arm a run whose execution fell short in a retryable way; return success.

        Within the open retry window an unavailable target entity is awaited
        (e.g. its integration is still loading) and a closing move that the
        safety rule cut short waits for the window contact to close — whether
        it was blocked outright or clamped to the ventilation position —
        instead of giving up for the day.
        """
        if occ.retry_until is None or dt_util.now() >= occ.retry_until:
            return False
        if outcome.result == RESULT_UNAVAILABLE and outcome.unavailable_entity_id:
            reason = outcome.reason or f"{outcome.unavailable_entity_id} is unavailable"
            entity_ids = {outcome.unavailable_entity_id}
        elif outcome.result == RESULT_BLOCKED_SAFETY and cover.contact_entity_id:
            reason = outcome.reason or "safety rule blocks closing"
            entity_ids = {cover.contact_entity_id}
            run.safety_blocked = True
        elif outcome.safety_clamped and cover.contact_entity_id:
            # The cover sits at the ventilation position; the target is still
            # pending. Keep that partial outcome for the expiry log.
            reason = outcome.reason or "clamped to the ventilation position"
            entity_ids = {cover.contact_entity_id}
            run.safety_clamped = True
            run.clamped_result = outcome.result
            run.clamped_reason = outcome.reason
        else:
            return False
        self._arm_run(occ, run, entity_ids, reason)
        if first_fire:
            self._log_run(occ, run, RESULT_ARMED, reason)
        return True

    def _finish_run(
        self, occ: Occurrence, run: AssignmentRun, result: str, reason: str | None
    ) -> None:
        """Mark a run done for today and log the outcome."""
        self._disarm(run)
        run.status = RUN_STATE_DONE
        run.result = result
        run.reason = reason
        run.armed_until = None
        self._log_run(occ, run, result, reason)

    def _log_run(
        self, occ: Occurrence, run: AssignmentRun, result: str, reason: str | None
    ) -> None:
        """Write to the coordinator's action log + event bus."""
        self.coordinator.log_action(
            scenario_id=occ.scenario_id,
            scenario_name=occ.scenario_name,
            cover_item_id=run.cover_item_id,
            cover_name=run.cover_name,
            result=result,
            reason=reason,
            position=run.target_position,
        )

    # ------------------------------------------------------ unconfirmed moves

    def _watch_unconfirmed(
        self, outcome: ExecutionOutcome, on_reached: Callable[[], None]
    ) -> None:
        """Watch a move the device did not acknowledge; call back on arrival.

        Event-driven and outside the scheduler lock: the next covers are not
        held up. Ends at arrival or after ``UNCONFIRMED_WATCH_SECONDS``; a
        cover that never gets there keeps its failed outcome.
        """
        move = outcome.unconfirmed
        if move is None or self._shutdown:
            return
        if unconfirmed_move_reached(self.hass.states.get(move.entity_id), move):
            on_reached()
            return

        unsubs: list[CALLBACK_TYPE] = []

        @callback
        def _cancel() -> None:
            for unsub in unsubs:
                unsub()
            unsubs.clear()
            self._unconfirmed_watches.discard(_cancel)

        @callback
        def _on_state_change(event: Event[EventStateChangedData]) -> None:
            if unconfirmed_move_reached(event.data["new_state"], move):
                _cancel()
                on_reached()

        @callback
        def _on_timeout(_now: datetime) -> None:
            _cancel()

        unsubs.append(
            async_track_state_change_event(
                self.hass, [move.entity_id], _on_state_change
            )
        )
        unsubs.append(
            async_call_later(self.hass, UNCONFIRMED_WATCH_SECONDS, _on_timeout)
        )
        self._unconfirmed_watches.add(_cancel)

    def _watch_unconfirmed_run(
        self, scenario_id: str, cover_item_id: str, outcome: ExecutionOutcome
    ) -> None:
        """Turn a planned run's failed outcome into executed once the cover arrives."""
        plan_date = self._plan_date

        @callback
        def _on_reached() -> None:
            # Look the run up again: a config save rebuilds the plan and
            # carries outcomes over into new run objects.
            if self._plan_date != plan_date:
                return
            for occ in self._plan:
                run = occ.runs.get(cover_item_id)
                if (
                    occ.scenario_id != scenario_id
                    or run is None
                    or run.status != RUN_STATE_DONE
                    or run.result != RESULT_UNAVAILABLE
                ):
                    continue
                run.result = RESULT_EXECUTED
                run.reason = unconfirmed_reached_reason(outcome.reason)
                self._log_run(occ, run, run.result, run.reason)
                self.coordinator.notify_plan_changed()
                return

        self._watch_unconfirmed(outcome, _on_reached)

    # ----------------------------------------------------------------- re-arm

    def _arm_run(
        self,
        occ: Occurrence,
        run: AssignmentRun,
        rearm_entity_ids: set[str],
        reason: str,
    ) -> None:
        """Put a run into armed state, listening to failed external entities."""
        run.status = RUN_STATE_ARMED
        run.reason = reason
        run.armed_until = occ.retry_until
        if rearm_entity_ids != run.rearm_entity_ids or run.unsub_listener is None:
            self._disarm(run, keep_status=True)
            run.rearm_entity_ids = set(rearm_entity_ids)

            @callback
            def _on_state_change(_event: Event[EventStateChangedData]) -> None:
                self.hass.async_create_task(
                    self._async_rearm_check(occ, run),
                    name=f"{occ.scenario_name} re-arm check",
                )

            run.unsub_listener = async_track_state_change_event(
                self.hass, sorted(rearm_entity_ids), _on_state_change
            )

    async def _async_rearm_check(self, occ: Occurrence, run: AssignmentRun) -> None:
        """Re-evaluate an armed run after one of its entities changed."""
        async with self._lock:
            if self._shutdown or run.status != RUN_STATE_ARMED:
                return
            now = dt_util.now()
            if run.hold_until is None and (
                occ.retry_until is None or now >= occ.retry_until
            ):
                self._expire_run(occ, run)
            else:
                # An open-window delay outlives the retry window: the window
                # being shut during it is exactly what it waits for.
                await self._async_evaluate_run(occ, run, first_fire=False)
        # The evaluation may have started a delay that needs its own timer.
        await self._async_schedule_next_timer()
        self.coordinator.notify_plan_changed()

    def _disarm(self, run: AssignmentRun, *, keep_status: bool = False) -> None:
        """Remove the state-change listener of a run."""
        if run.unsub_listener:
            run.unsub_listener()
            run.unsub_listener = None
        if not keep_status:
            run.rearm_entity_ids = set()

    def _ensure_expiry_timer(self, occ: Occurrence) -> None:
        """Arm the expiry timer if any run of the occurrence is armed."""
        if occ.unsub_expiry or occ.retry_until is None:
            return
        if not any(r.status == RUN_STATE_ARMED for r in occ.runs.values()):
            return

        async def _on_expiry(_now: datetime) -> None:
            occ.unsub_expiry = None
            if self._shutdown:
                return
            async with self._lock:
                for run in occ.runs.values():
                    # A running open-window delay ends on its own timer.
                    if run.status == RUN_STATE_ARMED and run.hold_until is None:
                        self._expire_run(occ, run)
            self.coordinator.notify_plan_changed()

        occ.unsub_expiry = async_track_point_in_time(
            self.hass, _on_expiry, dt_util.as_utc(occ.retry_until)
        )

    def _expire_run(self, occ: Occurrence, run: AssignmentRun) -> None:
        """Retry window ended without the conditions being met."""
        self._disarm(run)
        run.status = RUN_STATE_EXPIRED
        # A run that spent its window blocked by the safety rule keeps that
        # outcome — "blocked" is what actually happened, not a mere timeout.
        # A clamped run likewise keeps the outcome of its partial move: the
        # cover did go to the ventilation position, it just never got the
        # chance to close all the way.
        if run.safety_blocked:
            run.result = RESULT_BLOCKED_SAFETY
        elif run.safety_clamped:
            run.result = run.clamped_result or RESULT_EXECUTED
            run.reason = run.clamped_reason or run.reason
        else:
            run.result = RESULT_EXPIRED
        run.armed_until = None
        self._log_run(occ, run, run.result, run.reason)

    # ------------------------------------------------------------ manual runs

    async def async_run_scenario(
        self,
        scenario_id: str,
        *,
        cover_item_id: str | None = None,
        ignore_conditions: bool = False,
    ) -> None:
        """Run a scenario now (panel "Run now" / service call).

        Manual runs are ephemeral: they neither consume nor mark today's
        planned occurrence.
        """
        data = self.coordinator.data_model
        scenario = data.scenario_by_id(scenario_id)
        if scenario is None:
            raise ValueError(f"Unknown scenario: {scenario_id}")

        for assignment in scenario.assignments:
            if cover_item_id and assignment.cover_item_id != cover_item_id:
                continue
            cover = data.covers.get(assignment.cover_item_id)
            if cover is None:
                continue
            result: str
            reason: str | None
            position = assignment.resolved_action(scenario.action).position
            if not ignore_conditions:
                conditions = [*scenario.conditions, *assignment.extra_conditions]
                evaluation = evaluate_conditions(
                    conditions,
                    self._get_state,
                    self._cover_context(cover),
                    self._sun_context(),
                )
                if not evaluation.passed:
                    result = RESULT_SKIPPED
                    reason = "; ".join(evaluation.failed_reasons)
                    self.coordinator.log_action(
                        scenario_id=scenario.id,
                        scenario_name=f"{scenario.name} (manual)",
                        cover_item_id=cover.id,
                        cover_name=cover.name,
                        result=result,
                        reason=reason,
                        position=position,
                    )
                    continue
            outcome = await self.executor.async_execute(
                cover, assignment.resolved_action(scenario.action)
            )
            log_entry = {
                "scenario_id": scenario.id,
                "scenario_name": f"{scenario.name} (manual)",
                "cover_item_id": cover.id,
                "cover_name": cover.name,
                "position": outcome.position,
            }
            self.coordinator.log_action(
                **log_entry, result=outcome.result, reason=outcome.reason
            )

            def _log_reached(
                entry: dict[str, Any] = log_entry, failed: ExecutionOutcome = outcome
            ) -> None:
                self.coordinator.log_action(
                    **entry,
                    result=RESULT_EXECUTED,
                    reason=unconfirmed_reached_reason(failed.reason),
                )

            self._watch_unconfirmed(outcome, _log_reached)

    # -------------------------------------------------------------- reporting

    def next_action_for_cover(self, cover_item_id: str) -> dict[str, Any] | None:
        """Earliest pending/armed action for one cover today."""
        now = dt_util.now()
        # The plan is sorted by time; an armed run (already fired, waiting
        # for its conditions) takes precedence over later planned runs.
        for occ in self._plan:
            run = occ.runs.get(cover_item_id)
            if run is None:
                continue
            if run.status == RUN_STATE_ARMED:
                return {
                    "when": occ.planned_at.isoformat(),
                    "scenario_id": occ.scenario_id,
                    "scenario_name": occ.scenario_name,
                    "position": run.target_position,
                    "armed": True,
                    "armed_until": (
                        run.armed_until.isoformat() if run.armed_until else None
                    ),
                    # Facade-relative triggers: not waiting for a condition
                    # but for this cover's own turn.
                    "fire_at": run.fire_at.isoformat() if run.fire_at else None,
                    "waiting_for": sorted(run.rearm_entity_ids),
                }
        for occ in self._plan:
            run = occ.runs.get(cover_item_id)
            if run is None:
                continue
            # A facade-relative scenario fires each cover at its own time;
            # the block's planned time is only the earliest of them.
            when = run.fire_at or occ.planned_at
            if run.status == RUN_STATE_IDLE and not occ.fired and when >= now:
                return {
                    "when": when.isoformat(),
                    "scenario_id": occ.scenario_id,
                    "scenario_name": occ.scenario_name,
                    "position": run.target_position,
                    "armed": False,
                }
        return None

    def first_occurrence_on(self, day: date) -> dict[str, Any] | None:
        """Earliest scenario firing on another day (the card's "tomorrow").

        Computed with the plan's own rules — weekdays, time of year, sun
        times, the day's random offset — but without building a plan: no
        outcomes, no timers. Cached until the next rebuild, since the sun
        solver is not free and every snapshot asks.
        """
        cached = self._first_occurrence_cache
        if cached is not None and cached[0] == day:
            return cached[1]
        data = self.coordinator.data_model
        tz = dt_util.get_default_time_zone()
        weekday = WEEKDAYS[day.weekday()]
        best: tuple[datetime, Scenario] | None = None
        for scenario in data.scenarios:
            if (
                not scenario.enabled
                or weekday not in scenario.weekdays
                or not scenario.active_on(day)
                or not any(a.cover_item_id in data.covers for a in scenario.assignments)
            ):
                continue
            planned: datetime | None = None
            if (
                scenario.trigger.type == TRIGGER_SUN_AZIMUTH
                and scenario.trigger.az_relative
            ):
                rel = compute_relative_occurrence(
                    scenario,
                    day,
                    {
                        a.cover_item_id: cover.azimuth
                        for a in scenario.assignments
                        if (cover := data.covers.get(a.cover_item_id)) is not None
                    },
                    lambda target: self.azimuth_crossing_local(target, day),
                )
                planned = rel[1] if rel else None
            else:
                times = compute_occurrence_times(
                    scenario, day, tz, self._sun_resolver, self._position_resolver
                )
                planned = times[1] if times else None
            if planned is not None and (best is None or planned < best[0]):
                best = (planned, scenario)
        result = (
            {
                "when": best[0].isoformat(),
                "scenario_id": best[1].id,
                "scenario_name": best[1].name,
            }
            if best
            else None
        )
        self._first_occurrence_cache = (day, result)
        return result

    def next_action_global(self) -> dict[str, Any] | None:
        """Earliest pending action across all covers today."""
        now = dt_util.now()
        for occ in self._plan:  # plan is sorted by time
            if occ.fired or occ.planned_at < now or not occ.runs:
                continue
            return {
                "when": occ.planned_at.isoformat(),
                "scenario_id": occ.scenario_id,
                "scenario_name": occ.scenario_name,
                "covers": [r.cover_name for r in occ.runs.values()],
            }
        return None
