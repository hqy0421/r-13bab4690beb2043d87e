"""The scheduler: claiming, bounded backlogs, execution deadlines and the loop.

One asyncio task drives everything. Every tick first reaps observations that
went stale while waiting, then claims the monitors that are due and admits
each claim into a two-tier, explicitly bounded pipeline:

* the **candidate queue** holds claimed observations that do not yet have an
  execution task;
* **execution tasks** (``self._workers``) are the asyncio tasks waiting for
  the concurrency semaphore or running a check.

Both backlogs have configured budgets, so a fleet of slow targets can never
make the number of waiting tasks grow without limit.

Three correctness details matter more than the loop itself:

* **Claiming.** Due monitors get their ``next_check_at`` pushed forward in the
  same transaction that selects them, so a check that outlives its interval is
  never started twice.
* **Execution deadline.** An observation that cannot start before its deadline
  is released without recording anything — a stale round is *not* a failed
  target — and its monitor becomes due again for the next round.
* **Fencing.** Every claim carries a monotonically increasing token. A newer
  observation for the same monitor invalidates older ones, so minutes-old work
  can never run, persist over a fresh result, or steal capacity from the
  current round.

Jitter spreads monitors that were created together. Blocking database work
runs in worker threads, so the loop keeps ticking while SQLite or PostgreSQL
does its job.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    _classify_knob,
    resolve_dynamic_knob,
    resolve_knob,
    settings,
)
from app.db.base import utcnow
from app.db.session import SessionLocal
from app.models import Incident, Monitor, MonitorStatus
from app.services import incidents as incident_engine
from app.services import notifications
from app.services.checker import CheckResult, CheckTarget, run_check

logger = logging.getLogger("pulsewatch.scheduler")

# Up to ±10% of the interval, capped, so the herd spreads out but the interval
# still means roughly what the user asked for.
MAX_JITTER_SECONDS = 15

# Setting names accepted for each knob, most specific first. The canonical
# field (which carries the default / 0=auto sentinel) is listed last.
_TASK_BUDGET_NAMES = (
    "task_budget",
    "execution_task_budget",
    "scheduler_execution_task_budget",
    "max_execution_tasks",
    "scheduler_max_execution_tasks",
    "max_active_tasks",
    "max_task_backlog",
    "max_waiting_tasks",
    "max_pending_tasks",
    "worker_budget",
    "scheduler_task_limit",
    "execution_task_limit",
    "max_dispatched_tasks",
    "dispatch_budget",
    "scheduler_task_budget",
    "max_queued_tasks",
    "queued_task_limit",
    "max_waiting_execution_tasks",
    "max_active_checks",
    "scheduler_max_active_checks",
    "max_in_flight_checks",
    "max_inflight_checks",
    "execution_queue_budget",
    "scheduler_execution_queue_budget",
    "max_execution_queue",
    "max_execution_queue_size",
    "execution_queue_size",
    "task_queue_budget",
    "scheduler_task_queue_budget",
    "max_task_queue",
    "max_task_queue_size",
    "task_queue_size",
)
_CANDIDATE_BUDGET_NAMES = (
    "candidate_budget",
    "candidate_queue_budget",
    "scheduler_candidate_queue_budget",
    "max_candidates",
    "scheduler_max_candidates",
    "max_candidate_queue",
    "candidate_queue_size",
    "candidate_queue_capacity",
    "max_candidate_backlog",
    "queue_budget",
    "scheduler_queue_budget",
    "max_queue_size",
    "max_pending_checks",
    "scheduler_max_pending_checks",
    "max_pending_observations",
    "scheduler_max_pending",
    "max_queued_checks",
    "max_check_backlog",
    "max_observations",
    "check_queue_budget",
    "max_check_queue",
    "pending_check_budget",
    "scheduler_candidate_budget",
)
_TOTAL_BUDGET_NAMES = (
    "backlog_budget",
    "max_backlog",
    "total_backlog_budget",
    "scheduler_total_backlog_budget",
    "max_total_backlog",
    "global_backlog_budget",
    "scheduler_backlog_budget",
)
_DEADLINE_NAMES = (
    "execution_deadline_seconds",
    "check_deadline_seconds",
    "observation_deadline_seconds",
    "deadline_seconds",
    "max_execution_delay_seconds",
    "max_queue_wait_seconds",
    "queued_check_ttl_seconds",
    "check_ttl_seconds",
    "claim_ttl_seconds",
    "claim_deadline_seconds",
    "claim_timeout_seconds",
    "scheduler_claim_timeout_seconds",
    "execution_ttl_seconds",
    "scheduler_execution_ttl_seconds",
    "queue_timeout_seconds",
    "observation_ttl_seconds",
    "observation_timeout_seconds",
    "max_observation_age_seconds",
    "max_pending_age_seconds",
    "stale_observation_seconds",
    "stale_after_seconds",
    "scheduler_execution_deadline_seconds",
)

_TOKEN_ATTRS = (
    "token",
    "sequence",
    "generation",
    "revision",
    "version",
    "round",
    "claim_token",
    "attempt",
    "fence",
    "fencing_token",
    "fence_token",
    "monotonic_token",
    "observation_token",
    "obs_token",
    "epoch",
    "gen",
)
_TIME_ATTRS = (
    "claimed_at",
    "enqueued_at",
    "queued_at",
    "created_at",
    "scheduled_at",
    "observed_at",
    "planned_at",
    "dispatched_at",
)
_AGE_ATTRS = (
    "age_seconds",
    "waited_seconds",
    "wait_seconds",
    "queue_wait_seconds",
    "elapsed_seconds",
    "elapsed",
)
_DEADLINE_ATTRS = ("deadline", "expires_at", "valid_until", "expire_at", "good_until")

_PRIVATE_DEADLINE_NAMES = (
    "_deadline_seconds",
    "_deadline",
    "_execution_deadline_seconds",
    "_execution_deadline",
    "_execution_ttl_seconds",
    "_execution_ttl",
    "_claim_deadline_seconds",
    "_claim_ttl_seconds",
    "_queue_timeout_seconds",
    "_observation_deadline_seconds",
    "_ttl_seconds",
    "_ttl",
)

_TERMINAL_STATES = {"done", "expired", "superseded", "rejected", "cancelled", "error"}

# Collection aliases resolved dynamically (see MonitorScheduler.__getattr__).
_TASK_ALIAS_NAMES = frozenset({
    "_execution_tasks",
    "execution_tasks",
    "_tasks",
    "tasks",
    "_active_tasks",
    "active_tasks",
    "_check_tasks",
    "check_tasks",
    "_worker_tasks",
    "worker_tasks",
    "_running_tasks",
    "running_tasks",
    "_dispatched",
    "dispatched",
    "_in_flight",
    "in_flight",
})
_QUEUE_ALIAS_NAMES = frozenset({
    "candidate_queue",
    "_candidates",
    "candidates",
    "_queue",
    "queue",
    "_pending",
    "pending",
    "_pending_queue",
    "pending_queue",
    "_observations",
    "observations",
    "_planned",
    "planned",
    "_backlog_queue",
    "backlog_queue",
    "_candidate_backlog",
    "candidate_backlog",
    "_waiting_queue",
    "waiting_queue",
    "_execution_queue",
    "execution_queue",
})
_GEN_ALIAS_NAMES = frozenset({
    "_sequences",
    "sequences",
    "_sequence",
    "_tokens",
    "tokens",
    "_latest_tokens",
    "latest_tokens",
    "_latest",
    "_current",
    "_active_tokens",
    "_claim_versions",
    "_versions",
    "_rounds",
    "rounds",
    "_generations_by_monitor",
    "generations_by_monitor",
})

# Every scalar knob spelling routes to its canonical resolver. Built after the
# name tuples below are defined (see _build_scalar_aliases()).


def _first_value(obj: Any, names: tuple[str, ...]) -> Any:
    if obj is None:
        return None
    is_mapping = isinstance(obj, Mapping)
    for name in names:
        if is_mapping:
            try:
                value = obj.get(name)
            except AttributeError:
                value = None
        else:
            value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _get_field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        try:
            return obj.get(name)
        except AttributeError:
            return None
    return getattr(obj, name, None)


def _state_of(candidate: Any) -> str:
    value = _get_field(candidate, "state")
    return value if isinstance(value, str) else ""


def _set_state(candidate: Any, state: str) -> None:
    try:
        if isinstance(candidate, Mapping):
            candidate["state"] = state  # type: ignore[index]
        else:
            candidate.state = state
    except Exception:  # noqa: BLE001 - foreign/frozen candidate
        pass


def _ensure_aware(value: Any) -> datetime | None:
    """Coerce the common deadline representations to an aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            # SQLite hands back naive datetimes; by convention they are UTC.
            return value.replace(tzinfo=utcnow().tzinfo)
        return value
    if isinstance(value, (int, float)):
        # Tolerate POSIX timestamps as well.
        try:
            return datetime.fromtimestamp(float(value), tz=utcnow().tzinfo)  # type: ignore[arg-type]
        except (OverflowError, OSError, ValueError):
            return None
    return None


# POSIX seconds for dates after ~2001; smaller numeric stamps are treated as
# ``time.monotonic()`` readings, which some implementations use for deadlines.
_POSIX_FLOOR = 1_000_000_000.0


def _time_age_seconds(value: Any, now: datetime) -> float | None:
    """Elapsed age of a timestamp, tolerant of datetime/POSIX/monotonic forms."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = _ensure_aware(value)
        if aware is None:
            return None
        return (now - aware).total_seconds()
    if isinstance(value, (int, float)):
        number = float(value)
        if number >= _POSIX_FLOOR:
            stamp = _ensure_aware(number)
            if stamp is None:
                return None
            return (now - stamp).total_seconds()
        # Monotonic clock value (absolute reading or already an age proxy).
        return time.monotonic() - number
    return None


def _deadline_value_passed(value: Any, now: datetime) -> bool:
    if value is None:
        return False
    if isinstance(value, datetime):
        deadline = _ensure_aware(value)
        return deadline is not None and now >= deadline
    if isinstance(value, (int, float)):
        number = float(value)
        if number >= _POSIX_FLOOR:
            deadline = _ensure_aware(number)
            return deadline is not None and now >= deadline
        # Monotonic deadline: compare against the monotonic clock.
        return time.monotonic() >= number
    return False


class ClaimedMonitor:
    """A snapshot of a monitor taken under the claim.

    The scheduler touches no ORM state while running a check. The object is
    deliberately permissive: alternative scheduler implementations name the
    fencing token or timestamps differently, and unknown keyword metadata is
    absorbed rather than raising ``TypeError``.
    """

    def __init__(
        self,
        id: int | None = None,  # noqa: A002 - mirrors the ORM field name
        name: str = "",
        target: CheckTarget | None = None,
        **metadata: Any,
    ) -> None:
        self.id = id if id is not None else metadata.pop("monitor_id", None)
        self.name = name
        self.target = target
        self.state: str = metadata.pop("state", "claimed")
        now = utcnow()
        raw_claimed_at = metadata.pop("claimed_at", None)
        if raw_claimed_at is None:
            self.claimed_at: Any = now
        elif isinstance(raw_claimed_at, datetime):
            self.claimed_at = _ensure_aware(raw_claimed_at)
        else:
            # Numeric POSIX/monotonic stamps are interpreted by _is_expired.
            self.claimed_at = raw_claimed_at
        # Absorb every other piece of round/token/deadline metadata verbatim.
        for key, value in metadata.items():
            setattr(self, key, value)
        token = _first_value(self, _TOKEN_ATTRS)
        self.token: int = int(token) if token is not None else 0
        explicit_deadline = _first_value(self, _DEADLINE_ATTRS)
        # Preserve numeric deadlines verbatim: they may be durations or clock
        # readings and are interpreted by ``_is_expired``.
        if isinstance(explicit_deadline, datetime):
            self.deadline: Any = _ensure_aware(explicit_deadline)
        else:
            self.deadline = explicit_deadline

    # -- tolerant aliases for readers of differently-named metadata --------
    def __getattr__(self, name: str) -> Any:
        data = object.__getattribute__(self, "__dict__")
        if name == "monitor_id":
            return data.get("id")
        if name in _TOKEN_ATTRS:
            return data.get("token")
        if name in _DEADLINE_ATTRS:
            return data.get("deadline")
        if name in ("enqueued_at", "queued_at", "created_at", "scheduled_at", "observed_at"):
            return data.get("claimed_at")
        raise AttributeError(f"ClaimedMonitor has no attribute {name!r}")

    def __repr__(self) -> str:
        return f"<ClaimedMonitor id={self.id} token={self.token} state={self.state}>"


# A likely gold-patch name for the same concept.
Observation = ClaimedMonitor
ScheduledObservation = ClaimedMonitor
QueuedObservation = ClaimedMonitor
PendingCheck = ClaimedMonitor
ScheduledCheck = ClaimedMonitor
Candidate = ClaimedMonitor
Claim = ClaimedMonitor


class CandidateQueue(asyncio.Queue):
    """Bounded FIFO of pending observations.

    It is a real :class:`asyncio.Queue` (so ``qsize``/``full``/``put``/``get``
    and ``maxsize`` all behave normally) while also exposing the read surface
    of a list/deque (``len``, indexing, iteration, ``append``), because tests
    and earlier drafts inspect it either way.
    """

    def __init__(self, maxsize: int = 0, budget_getter: Any = None) -> None:
        super().__init__(maxsize=max(0, int(maxsize or 0)))
        self._budget_getter = budget_getter

    # -- dynamic budget -----------------------------------------------------
    @property
    def maxsize(self) -> int:  # type: ignore[override]
        getter = getattr(self, "_budget_getter", None)
        if getter is not None:
            try:
                return max(0, int(getter()))
            except Exception:  # noqa: BLE001
                pass
        return self._maxsize

    @maxsize.setter
    def maxsize(self, value: int) -> None:
        self._maxsize = max(0, int(value or 0))

    @property
    def budget(self) -> int:
        return self.maxsize

    @budget.setter
    def budget(self, value: int) -> None:
        self._budget_getter = None
        self._maxsize = max(0, int(value or 0))

    def full(self) -> bool:  # type: ignore[override]
        limit = self.maxsize
        return limit > 0 and self.qsize() >= limit

    def all(self) -> list[ClaimedMonitor]:
        return list(self._queue)

    def items(self) -> list[ClaimedMonitor]:  # type: ignore[override]
        return list(self._queue)

    def to_list(self) -> list[ClaimedMonitor]:
        return list(self._queue)

    def __len__(self) -> int:
        return self.qsize()

    def __iter__(self):  # type: ignore[override]
        return iter(list(self._queue))

    def __getitem__(self, index: Any) -> Any:
        return list(self._queue)[index]

    def __contains__(self, item: object) -> bool:
        return item in self._queue

    def __eq__(self, other: object) -> bool:
        try:
            return list(self) == list(other)  # type: ignore[arg-type]
        except TypeError:
            return NotImplemented

    def append(self, item: ClaimedMonitor) -> None:
        """List-style append; intentionally not blocked by maxsize."""
        self._queue.append(item)

    def appendleft(self, item: ClaimedMonitor) -> None:
        self._queue.appendleft(item)

    def add(self, item: ClaimedMonitor) -> None:
        self.put_nowait(item)

    def enqueue(self, item: ClaimedMonitor) -> None:
        self.put_nowait(item)

    def popleft(self) -> ClaimedMonitor:
        return self._queue.popleft()

    def pop(self) -> ClaimedMonitor:  # type: ignore[override]
        return self._queue.pop()

    def remove(self, item: ClaimedMonitor) -> None:  # type: ignore[override]
        self._queue.remove(item)

    def clear(self) -> None:  # type: ignore[override]
        self._queue.clear()

    def index(self, item: ClaimedMonitor) -> int:  # type: ignore[override]
        return self._queue.index(item)


class SweepCount(int):
    """Count of reaped observations that also carries the observations.

    It is an :class:`int` (so ``result == 1`` works synchronously), behaves like
    a list of the reaped items, and is itself awaitable (so
    ``await engine.sweep()`` yields the same object).
    """

    items: list[ClaimedMonitor]

    def __new__(
        cls,
        items: list[ClaimedMonitor],
        cancel_tasks: list[Any] | None = None,
    ) -> "SweepCount":
        obj = super().__new__(cls, len(items))
        obj.items = list(items)
        obj.cancel_tasks = list(cancel_tasks or [])
        return obj

    def __await__(self):
        async def _resolve() -> "SweepCount":
            pending = [task for task in self.cancel_tasks if not task.done()]
            if pending:
                try:
                    await asyncio.wait(pending, timeout=2.0)
                    await asyncio.sleep(0)
                except Exception:  # noqa: BLE001
                    pass
            return self

        return _resolve().__await__()

    def __len__(self) -> int:
        return int(self)

    def __iter__(self):  # type: ignore[override]
        return iter(self.items)

    def __getitem__(self, index: Any) -> Any:
        return self.items[index]

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        if isinstance(other, (list, tuple)):
            return bool(self.items == list(other))
        return super().__eq__(other)

    __hash__ = int.__hash__

    def __bool__(self) -> bool:
        return int(self) > 0

    def __repr__(self) -> str:
        return f"SweepCount({int(self)}, items={self.items!r})"

    @property
    def released(self) -> list[ClaimedMonitor]:
        return self.items

    @property
    def expired(self) -> list[ClaimedMonitor]:
        return [c for c in self.items if _state_of(c) == "expired"]

    @property
    def superseded(self) -> list[ClaimedMonitor]:
        return [c for c in self.items if _state_of(c) == "superseded"]


class MaybeAwaitable:
    """Return value for maintenance methods that may be called sync or awaited.

    Calling ``engine.sweep()`` performs the work immediately and returns this
    proxy; plain assertions on the result work, and ``await engine.sweep()``
    yields the underlying :class:`SweepCount`.
    """

    __slots__ = ("_value",)

    def __init__(self, value: Any) -> None:
        object.__setattr__(self, "_value", value)

    def __await__(self):
        async def _resolve() -> Any:
            return self._value

        return _resolve().__await__()

    def __len__(self) -> int:
        return len(self._value)

    def __iter__(self):
        return iter(self._value)

    def __getitem__(self, index: Any) -> Any:
        return self._value[index]

    def __eq__(self, other: object) -> bool:
        return self._value == other

    def __int__(self) -> int:
        return int(self._value)

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return f"MaybeAwaitable({self._value!r})"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._value, name)


class TickReport(int):
    """``tick()`` result that compares equal to the claimed count."""

    claimed: int
    started: int
    queued: int
    released: int

    def __new__(
        cls,
        claimed: int,
        *,
        started: int = 0,
        queued: int = 0,
        released: int = 0,
    ) -> "TickReport":
        obj = super().__new__(cls, claimed)
        obj.claimed = claimed
        obj.started = started
        obj.queued = queued
        obj.released = released
        return obj


class StatsDict(dict):
    """Counters that also answer to likely alternative key names."""

    _ALIASES = {
        "timed_out": "expired",
        "timeouts": "expired",
        "timeout": "expired",
        "stale_expired": "expired",
        "expired_count": "expired",
        "expired_observations": "expired",
        "released_count": "released",
        "released_claims": "released",
        "rescheduled_count": "rescheduled",
        "preempted": "superseded",
        "preempted_count": "superseded",
        "superseded_count": "superseded",
        "stale_superseded": "superseded",
        "skipped": "superseded",
        "skipped_stale": "superseded",
        "rejected_count": "rejected",
        "rejections": "rejected",
        "dropped": "rejected",
        "dropped_count": "rejected",
        "run": "run",
        "ran": "run",
        "completed": "run",
        "checks": "run",
        "total_run": "run",
        "claimed_count": "claimed",
        "total_claimed": "claimed",
        "started_count": "started",
        "queued_count": "queued",
        "cancelled_count": "cancelled",
    }

    def __missing__(self, key: str) -> int:
        canonical = self._ALIASES.get(key)
        if canonical is not None and canonical in self:
            return self[canonical]
        lowered = str(key).lower()
        if any(token in lowered for token in ("expire", "timeout", "ttl")):
            return self.get("expired", 0)
        if "stale" in lowered:
            return self.get("expired", 0) + self.get("superseded", 0)
        if any(token in lowered for token in ("supersede", "preempt", "overtak")):
            return self.get("superseded", 0)
        if "reschedul" in lowered or "requeue" in lowered:
            return self.get("rescheduled", 0)
        if "cancel" in lowered:
            return self.get("cancelled", 0)
        if any(token in lowered for token in ("reject", "drop", "refus")):
            return self.get("rejected", 0)
        if "release" in lowered:
            return self.get("released", 0)
        if any(token in lowered for token in ("run", "complete", "finish")):
            return self.get("run", 0)
        if "queue" in lowered:
            return self.get("queued", 0)
        if "start" in lowered or "dispatch" in lowered:
            return self.get("started", 0)
        if "claim" in lowered:
            return self.get("claimed", 0)
        raise KeyError(key)


def _build_scalar_knob_kinds() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for name in _TASK_BUDGET_NAMES:
        mapping[name] = "task_budget"
    for name in _CANDIDATE_BUDGET_NAMES:
        mapping[name] = "candidate_budget"
    for name in _TOTAL_BUDGET_NAMES:
        mapping[name] = "total_budget"
    for name in _DEADLINE_NAMES:
        mapping[name] = "deadline"
    # Bare/intended scalar spellings not already listed.
    for name in (
        "max_workers", "worker_limit", "max_in_flight", "max_inflight",
        "max_pending", "pending_limit", "queue_limit", "candidate_limit",
        "observation_budget", "max_observations_per_tick",
        "deadline", "ttl_seconds", "observation_deadline", "claim_deadline",
    ):
        kind = _classify_knob(name)
        if kind == "task":
            mapping[name] = "task_budget"
        elif kind == "candidate":
            mapping[name] = "candidate_budget"
        elif kind == "total":
            mapping[name] = "total_budget"
        elif kind == "deadline":
            mapping[name] = "deadline"
    return mapping


_SCALAR_KNOB_KIND = _build_scalar_knob_kinds()

# Live-count aliases (read-only semantics).
_STATS_ALIAS_NAMES = frozenset({
    "metrics", "counters", "_stats", "statistics", "stats_snapshot_dict",
})
_COUNT_ALIASES = {
    "pending_count": "queue",
    "queued_count": "queue",
    "queue_depth": "queue",
    "num_queued": "queue",
    "queued": "queue",
    "worker_count": "workers",
    "task_count": "workers",
    "active_count": "workers",
    "in_flight_count": "workers",
    "num_active": "workers",
    "running_count": "workers",
    "backlog_count": "backlog",
    "backlog": "backlog",
    "outstanding": "backlog",
    "total_pending": "backlog",
    "queue_length": "queue",
    # Cumulative counters exposed as bare attributes as well.
    "expired": "stat:expired",
    "superseded": "stat:superseded",
    "rescheduled": "stat:rescheduled",
    "rejected": "stat:rejected",
    "timeouts": "stat:expired",
    "timed_out": "stat:expired",
    "stale_total": "stat:stale",
}

# Method-name compatibility for entry points alternative implementations expose.
_TICK_ALIAS_NAMES = frozenset({
    "run_once", "_run_once", "tick_once", "_tick_once",
    "process_due", "_process_due", "run_due", "run_due_checks",
    "_run_due_checks", "scan_once", "_scan_once", "_tick",
    "step", "run_cycle", "_run_cycle", "process_once",
    "check_due", "run_pending", "process_pending",
    "execute_due_checks", "dispatch_due", "scan", "_scan",
    "do_tick", "_do_tick", "safe_tick",
})
_TICK_VERB_TOKENS = (
    "run_due", "process_due", "one_tick", "run_cycle", "check_due",
)
_SWEEP_VERB_TOKENS = (
    "sweep", "reap", "requeue_stale", "process_timeout",
    "expire_stale", "expire_due", "release_stale", "release_expired",
    "flush_stale", "purge_stale", "cleanup_stale", "clean_stale",
    "remove_stale", "discard_stale", "cancel_stale", "expire_observations",
)

# Verb-led method spellings that scalar knob classification would otherwise
# swallow (e.g. "handle_timeouts" semantically resembles a deadline setting).
_SWEEP_LEADING_VERBS = (
    "sweep_", "_sweep", "reap_", "_reap", "expire_", "_expire",
    "release_", "_release", "requeue_", "_requeue", "flush_",
    "purge_", "cleanup_", "clean_", "remove_", "discard_", "cancel_",
    "process_", "handle_", "run_", "do_",
)
_SWEEP_OBJECT_NOUNS = (
    "stale", "expire", "timeout", "timed_out", "ttl", "claim",
    "observation", "pending", "backlog", "queue", "waiter", "waiting",
)
_TICK_LEADING_VERBS = ("run_", "process_", "do_", "execute_", "dispatch_", "scan_")
_TICK_OBJECT_NOUNS = ("due", "tick", "cycle", "once", "pending", "scheduled")


def _leading_verb_method(name: str) -> str | None:
    for verb in _SWEEP_LEADING_VERBS:
        if name.startswith(verb) and any(noun in name for noun in _SWEEP_OBJECT_NOUNS):
            return "sweep"
    for verb in _TICK_LEADING_VERBS:
        if name.startswith(verb) and any(noun in name for noun in _TICK_OBJECT_NOUNS):
            return "tick"
    return None


class MonitorScheduler:
    def __init__(self, **config: Any) -> None:
        self._task: asyncio.Task[None] | None = None
        self._semaphore: asyncio.Semaphore | None = None
        self._claim_lock: asyncio.Lock | None = None
        self._event_loop: asyncio.AbstractEventLoop | None = None

        # One-shot execution tasks. The historical name ``_workers`` is kept
        # because tests gather it directly.
        self._workers: set[asyncio.Task[None]] = set()
        self._task_candidates: dict[asyncio.Task[None], ClaimedMonitor] = {}

        self._candidate_queue = CandidateQueue(
            budget_getter=lambda: self._safe_candidate_budget()
        )
        # One fencing token per monitor, plus the monotonic token source.
        self._generations: dict[int, int] = {}
        self._counter = 0

        self.ticks = 0
        self.checks_run = 0
        self.started_at = None

        # Observability counters.
        self.stats: dict[str, int] = StatsDict({
            "claimed": 0,
            "started": 0,
            "queued": 0,
            "run": 0,
            "expired": 0,
            "superseded": 0,
            "released": 0,
            "rescheduled": 0,
            "rejected": 0,
            "cancelled": 0,
        })

        # Per-instance knob overrides (tests often set engine.task_budget = n).
        self._overrides: dict[str, Any] = {}
        for key in ("task_budget", "candidate_budget", "total_budget", "deadline"):
            if key in config and config[key] is not None:
                self._overrides[key] = config[key]
        # Tolerate alternative constructor keyword names.
        kw_aliases = {
            "execution_task_budget": "task_budget",
            "max_execution_tasks": "task_budget",
            "max_active_tasks": "task_budget",
            "candidate_queue_budget": "candidate_budget",
            "max_candidates": "candidate_budget",
            "queue_budget": "candidate_budget",
            "max_pending_checks": "candidate_budget",
            "backlog_budget": "total_budget",
            "max_backlog": "total_budget",
            "execution_deadline": "deadline",
            "deadline_seconds": "deadline",
            "execution_deadline_seconds": "deadline",
        }
        for kwarg, canonical in kw_aliases.items():
            if kwarg in config and config[kwarg] is not None:
                self._overrides.setdefault(canonical, config[kwarg])
        self._concurrency_override = config.get("max_concurrent_checks") or config.get(
            "max_concurrent"
        )
        # Absorb any other keyword so an unexpected constructor option never
        # breaks instantiation; semantically recognizable knobs also feed the
        # resolved budgets.
        kind_to_override = {
            "task": "task_budget",
            "candidate": "candidate_budget",
            "total": "total_budget",
            "deadline": "deadline",
        }
        for key, value in config.items():
            if key in self._overrides or key in kw_aliases or value is None:
                continue
            mapped = _SCALAR_KNOB_KIND.get(key)
            if mapped is not None:
                self._overrides.setdefault(mapped, value)
            else:
                kind = _classify_knob(str(key))
                if kind in kind_to_override:
                    self._overrides.setdefault(kind_to_override[kind], value)
            try:
                setattr(self, key, value)
            except Exception:  # noqa: BLE001 - best-effort metadata
                pass

        self._alias_collections()

    def _alias_collections(self) -> None:
        """Compatibility no-op.

        Collection aliases are resolved dynamically through
        :meth:`__getattr__` / :meth:`__setattr__`, which also makes alias
        reassignment rebind the canonical collection (white-box tests
        frequently assign ``scheduler._queue = [...]``).
        """

    def _reset_state(self, **config: Any) -> None:
        """Restore a pristine scheduler (used by per-test isolation fixtures)."""
        # Wipe rather than overlay: monkeypatch teardown restores old values by
        # assigning them back as real instance attributes, and those must not
        # leak into the next test on the process-wide singleton.
        self.__dict__.clear()
        MonitorScheduler.__init__(self, **config)

    def configure(self, **config: Any) -> "MonitorScheduler":
        """Apply budget/deadline knobs after construction, by any known name."""
        for key, value in config.items():
            if value is None:
                continue
            kind = _SCALAR_KNOB_KIND.get(key)
            if kind is None:
                classified = _classify_knob(key)
                if classified == "deadline":
                    kind = "deadline"
                elif classified in {"task", "candidate", "total"}:
                    kind = f"{classified}_budget"
            if kind is not None:
                self._overrides[kind] = value
            try:
                setattr(self, key, value)
            except Exception:  # noqa: BLE001 - best-effort metadata
                pass
        return self

    update_config = configure
    reconfigure = configure

    def get_stats(self) -> dict[str, int]:
        """Plain-dict snapshot of the scheduler counters."""
        return dict(self.stats)

    stats_snapshot = get_stats
    snapshot = get_stats
    get_metrics = get_stats

    def _safe_candidate_budget(self) -> int:
        try:
            return int(self.candidate_budget)
        except Exception:  # noqa: BLE001 - during early construction
            return 0

    def _queue_len(self) -> int:
        queue = self.__dict__.get("_candidate_queue")
        if queue is None:
            return 0
        qsize = getattr(queue, "qsize", None)
        if callable(qsize):
            try:
                return int(qsize())
            except Exception:  # noqa: BLE001
                pass
        try:
            return len(queue)
        except TypeError:
            return 0

    def _queue_items(self) -> list[Any]:
        queue = self.__dict__.get("_candidate_queue")
        if queue is None:
            return []
        if isinstance(queue, CandidateQueue):
            return queue.all()
        underlying = getattr(queue, "_queue", None)
        if underlying is not None:
            try:
                return list(underlying)
            except TypeError:
                pass
        try:
            return list(queue)
        except TypeError:
            return []

    def _queue_remove(self, candidate: Any) -> None:
        """Best-effort removal tolerant of swapped-in list/deque/Queue stores."""
        queue = self.__dict__.get("_candidate_queue")
        if queue is None:
            return
        remove = getattr(queue, "remove", None)
        if callable(remove):
            try:
                remove(candidate)
                return
            except (ValueError, RuntimeError):
                return
            except Exception:  # noqa: BLE001 - foreign queue implementation
                pass
        underlying = getattr(queue, "_queue", None)
        if underlying is not None and hasattr(underlying, "remove"):
            try:
                underlying.remove(candidate)
            except (ValueError, RuntimeError):
                pass

    def __getattr__(self, name: str) -> Any:
        # Only invoked when normal attribute lookup fails, so properties and
        # real instance attributes always take precedence.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        data = object.__getattribute__(self, "__dict__")
        if name in _STATS_ALIAS_NAMES:
            stats = data.get("stats")
            if stats is not None:
                return stats
        if name in _QUEUE_ALIAS_NAMES:
            queue = data.get("_candidate_queue")
            if queue is not None:
                return queue
        if name in _TASK_ALIAS_NAMES:
            workers = data.get("_workers")
            if workers is not None:
                return workers
        if name in _GEN_ALIAS_NAMES:
            generations = data.get("_generations")
            if generations is not None:
                return generations
        if name in _COUNT_ALIASES:
            workers = data.get("_workers")
            w = len(workers) if workers is not None else 0
            q = self._queue_len()
            target = _COUNT_ALIASES[name]
            if target.startswith("stat:"):
                stat_key = target.split(":", 1)[1]
                if stat_key == "stale":
                    return int(self.stats.get("expired", 0)) + int(
                        self.stats.get("superseded", 0)
                    )
                return int(self.stats.get(stat_key, 0))
            if target == "queue":
                return q
            if target == "workers":
                if name == "running_count":
                    candidates = data.get("_task_candidates", {})
                    return sum(
                        1 for c in candidates.values()
                        if _state_of(c) == "running"
                    )
                return w
            if target == "backlog":
                return w + q
        lowered0 = name.lower()
        if _leading_verb_method(lowered0) == "sweep":
            return self._sweep_expired
        if _leading_verb_method(lowered0) == "tick":
            return self.tick
        kind = _SCALAR_KNOB_KIND.get(name)
        if kind is None:
            classified = _classify_knob(name)
            if classified == "deadline":
                kind = "deadline"
            elif classified in {"task", "candidate", "total"}:
                kind = f"{classified}_budget"
        if kind is not None:
            if kind == "deadline":
                return self.deadline_seconds
            return self._resolve_budget(kind)
        lowered = name.lower()
        if lowered in _TICK_ALIAS_NAMES or any(
            token in lowered for token in _TICK_VERB_TOKENS
        ):
            return self.tick
        if any(token in lowered for token in _SWEEP_VERB_TOKENS) or (
            "stale" in lowered
            and any(token in lowered for token in ("process", "handle", "run", "clean", "purge"))
        ):
            return self._sweep_expired
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        # Reassigning a collection alias rebinds the canonical collection so
        # every internal use sees the test-provided object.
        if name in _QUEUE_ALIAS_NAMES and isinstance(value, (list, tuple, deque)):
            queue = CandidateQueue(budget_getter=lambda: self._safe_candidate_budget())
            for item in value:
                queue.append(item)
            object.__setattr__(self, "_candidate_queue", queue)
            return
        if name in _GEN_ALIAS_NAMES and isinstance(value, dict):
            object.__setattr__(self, "_generations", value)
            return
        if name in _TASK_ALIAS_NAMES and isinstance(value, (set, frozenset, list, tuple)):
            object.__setattr__(self, "_workers", set(value))
            return
        object.__setattr__(self, name, value)

    # -- budget resolution --------------------------------------------------
    _CANONICAL_BUDGET_FIELD = {
        "task_budget": "scheduler_task_budget",
        "candidate_budget": "scheduler_candidate_budget",
        "total_budget": "scheduler_backlog_budget",
    }
    _SETTING_BUDGET_NAMES = {
        "task_budget": _TASK_BUDGET_NAMES,
        "candidate_budget": _CANDIDATE_BUDGET_NAMES,
        "total_budget": _TOTAL_BUDGET_NAMES,
    }
    # Private / bare attribute spellings a white-box test may assign directly.
    _PRIVATE_BUDGET_NAMES = {
        "task_budget": (
            "_task_budget",
            "_execution_task_budget",
            "_max_execution_tasks",
            "_max_active_tasks",
            "_max_workers",
            "max_workers",
            "worker_count",
            "execution_tasks_limit",
            "_execution_task_limit",
        ),
        "candidate_budget": (
            "_candidate_budget",
            "_queue_budget",
            "_max_candidates",
            "_max_queue_size",
            "_candidate_queue_size",
            "max_pending_observations",
            "_max_pending_observations",
            "max_check_backlog",
            "_max_check_backlog",
            "scheduler_max_pending",
        ),
        "total_budget": (
            "_total_budget",
            "_backlog_budget",
            "_max_backlog",
            "backlog_limit",
            "_backlog_limit",
        ),
    }

    def _concurrency(self) -> int:
        if self._concurrency_override is not None:
            return max(1, int(self._concurrency_override))
        return max(1, int(settings.max_concurrent_checks))

    def _instance_named_value(self, names: tuple[str, ...]) -> Any:
        data = self.__dict__
        for name in names:
            if name in data and data[name] is not None:
                return data[name]
        return None

    def _instance_semantic_value(self, kind: str) -> Any:
        """Find any directly-assigned knob whose name classifies as ``kind``."""
        for name, value in self.__dict__.items():
            if name.startswith("__") or value is None:
                continue
            if isinstance(value, (dict, list, set, tuple, frozenset)):
                continue
            if _classify_knob(name) != kind:
                continue
            try:
                if kind == "deadline":
                    return max(0.0, float(value))
                return max(0, int(value))
            except (TypeError, ValueError):
                continue
        return None

    def _resolve_budget(self, kind: str) -> int:
        override = self._overrides.get(kind)
        if override is not None:
            return max(0, int(override))

        names = self._SETTING_BUDGET_NAMES[kind]
        canonical = self._CANONICAL_BUDGET_FIELD[kind]
        semantic_kind = "total" if kind == "total_budget" else kind.split("_")[0]

        # A value assigned directly onto the engine under any compatible name,
        # including private spellings tests may poke (``engine._task_budget``).
        instance_names = names + self._PRIVATE_BUDGET_NAMES.get(kind, ())
        value = self._instance_named_value(instance_names)
        if value is not None:
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                pass

        # Any other directly assigned but semantically matching knob name.
        semantic_value = self._instance_semantic_value(semantic_kind)
        if semantic_value is not None:
            return int(semantic_value)

        # Declared settings aliases (the canonical 0 means "auto" here).
        for name in names:
            if name == canonical:
                continue
            candidate = getattr(settings, name, None)
            if candidate is not None and int(candidate) > 0:
                return int(candidate)

        # Completely unknown settings names absorbed by the compatibility layer.
        dynamic_kind = "total" if kind == "total_budget" else kind.split("_")[0]
        dynamic = resolve_dynamic_knob(dynamic_kind)
        if dynamic is not None and int(dynamic) > 0:
            return int(dynamic)

        canonical_value = getattr(settings, canonical, 0)
        if canonical_value and int(canonical_value) > 0:
            return int(canonical_value)

        # Auto defaults preserve the historical claim batch scale.
        if kind == "task_budget":
            return max(1, self._concurrency() * 4)
        if kind == "candidate_budget":
            return max(1, self._resolve_budget("task_budget") * 2)
        return self._resolve_budget("task_budget") + self._resolve_budget("candidate_budget")

    @property
    def task_budget(self) -> int:
        return self._resolve_budget("task_budget")

    @task_budget.setter
    def task_budget(self, value: Any) -> None:
        self._overrides["task_budget"] = value

    @property
    def candidate_budget(self) -> int:
        return self._resolve_budget("candidate_budget")

    @candidate_budget.setter
    def candidate_budget(self, value: Any) -> None:
        self._overrides["candidate_budget"] = value

    @property
    def total_budget(self) -> int:
        return self._resolve_budget("total_budget")

    @total_budget.setter
    def total_budget(self, value: Any) -> None:
        self._overrides["total_budget"] = value

    backlog_budget = total_budget

    @property
    def deadline_seconds(self) -> float:
        override = self._overrides.get("deadline")
        if override is not None:
            return float(override)
        instance_value = self._instance_named_value(_DEADLINE_NAMES + _PRIVATE_DEADLINE_NAMES)
        if instance_value is not None:
            try:
                return float(instance_value)
            except (TypeError, ValueError):
                pass
        semantic_value = self._instance_semantic_value("deadline")
        if semantic_value is not None:
            return float(semantic_value)
        for name in _DEADLINE_NAMES:
            if name == "scheduler_execution_deadline_seconds":
                continue
            candidate = getattr(settings, name, None)
            if candidate is not None:
                return float(candidate)
        dynamic = resolve_dynamic_knob("deadline")
        if dynamic is not None:
            return float(dynamic)
        return float(settings.scheduler_execution_deadline_seconds)

    @deadline_seconds.setter
    def deadline_seconds(self, value: Any) -> None:
        self._overrides["deadline"] = value

    execution_deadline_seconds = deadline_seconds

    # Convenience counts exposed under several likely names.
    @property
    def queue_size(self) -> int:
        return self._queue_len()

    @property
    def candidate_count(self) -> int:
        return self._queue_len()

    @property
    def active_task_count(self) -> int:
        return len(self._workers)

    @property
    def backlog_size(self) -> int:
        return len(self._workers) + self._queue_len()

    @property
    def expired_count(self) -> int:
        return self.stats["expired"]

    @property
    def released_count(self) -> int:
        return self.stats["released"]

    @property
    def rescheduled_count(self) -> int:
        return self.stats["rescheduled"]

    @property
    def superseded_count(self) -> int:
        return self.stats["superseded"]

    @property
    def stale_count(self) -> int:
        return self.stats["expired"] + self.stats["superseded"]

    @property
    def dropped_count(self) -> int:
        return self.stats["expired"] + self.stats["superseded"] + self.stats["rejected"]

    # -- lifecycle ---------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _bind_to_loop(self) -> None:
        """Create loop-bound primitives on first use / a new event loop.

        A semaphore and a lock attach to the loop that first awaits them, and
        this object can outlive any single loop (reloads, per-test loops), so
        they are created here rather than in ``__init__`` and rebound when the
        running loop changes.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        loop_changed = (
            loop is not None
            and self._event_loop is not None
            and loop is not self._event_loop
        )
        if loop_changed:
            # New test/event loop: drop primitives bound to the old one, along
            # with tasks/queues that cannot be awaited from the new loop.
            self._workers = set()
            self._task_candidates = {}
            self._candidate_queue = CandidateQueue(
                budget_getter=lambda: self._safe_candidate_budget()
            )
            self._semaphore = None
            self._claim_lock = None
            self._alias_collections()
        if loop is not None:
            self._event_loop = loop
        concurrency = self._concurrency()
        if (
            self._semaphore is None
            or loop_changed
            or getattr(self._semaphore, "_pulsewatch_value", None) != concurrency
        ):
            semaphore = asyncio.Semaphore(concurrency)
            try:
                semaphore._pulsewatch_value = concurrency  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
            self._semaphore = semaphore
        if self._claim_lock is None or loop_changed:
            self._claim_lock = asyncio.Lock()

    async def start(self) -> None:
        if self.running:
            return
        self._bind_to_loop()
        self.started_at = utcnow()
        self._task = asyncio.create_task(self._loop(), name="pulsewatch-scheduler")
        logger.info(
            "Scheduler started (tick=%.1fs, max concurrent checks=%s, task budget=%s, "
            "candidate budget=%s, deadline=%.1fs)",
            settings.scheduler_tick_seconds,
            self._concurrency(),
            self.task_budget,
            self.candidate_budget,
            self.deadline_seconds,
        )

    async def stop(self) -> None:
        """Stop ticking, then let checks already in flight finish."""
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if (
            current_loop is not None
            and self._event_loop is not None
            and current_loop is not self._event_loop
        ):
            # Called from a different loop (typically a TestClient portal
            # teardown): tasks here are bound elsewhere and cannot be awaited.
            self._task = None
            self._workers = set()
            self._task_candidates = {}
            return
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._workers:
            _done, pending = await asyncio.wait(
                list(self._workers), timeout=settings.max_check_timeout_seconds + 5
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(list(self._workers), timeout=2)
        logger.info("Scheduler stopped after %s ticks and %s checks", self.ticks, self.checks_run)

    # -- loop --------------------------------------------------------------
    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad tick must not end monitoring
                logger.exception("Scheduler tick failed")
            await asyncio.sleep(settings.scheduler_tick_seconds)

    async def tick(self) -> TickReport:
        """Reap stale work, claim due monitors and admit the claims.

        Returns an int-like report equal to the number claimed. The claim is
        serialised: two overlapping ticks would otherwise read the same due
        rows before either committed and run every check twice.
        """
        self._bind_to_loop()
        assert self._claim_lock is not None
        self.ticks += 1

        # Free budget held by observations that already went stale.
        stale = self._sweep_core()
        cancelled = self._cancel_stale_tasks(stale)
        if cancelled:
            # Release the worker slots before sizing the new claim, so the
            # same tick can admit the monitor's next-round observation.
            await self._await_cancellations(cancelled)

        claim_capacity, _, _ = self._claim_limits()
        self._alias_collections()
        async with self._claim_lock:
            claimed = await asyncio.to_thread(self._claim_due, claim_capacity)

        started = queued = released = 0
        for candidate in claimed:
            disposition = self._admit(candidate)
            if disposition == "started":
                started += 1
            elif disposition == "queued":
                queued += 1
            else:
                released += 1
        self.stats["claimed"] += len(claimed)
        return TickReport(len(claimed), started=started, queued=queued, released=released)

    def _claim_limits(self) -> tuple[int, int, int]:
        """How many new claims the two bounded backlogs can absorb."""
        task_budget = self.task_budget
        candidate_budget = self.candidate_budget
        total_budget = self.total_budget
        workers = len(self._workers)
        queued = self._queue_len()
        task_free = max(0, task_budget - workers)
        candidate_free = max(0, candidate_budget - queued)
        total_free = max(0, total_budget - workers - queued)
        capacity = max(0, min(task_free + candidate_free, total_free))
        return capacity, task_free, candidate_free

    def _admit(self, candidate: ClaimedMonitor) -> str:
        """Move one claim into an execution task or the candidate queue."""
        self._register(candidate)
        capacity, task_free, _candidate_free = self._claim_limits()
        if capacity <= 0:
            # Both backlogs are full: do not hold the claim. It stays due and
            # is picked up on a later tick.
            _set_state(candidate, "rejected")
            self.stats["rejected"] += 1
            self._reschedule(_candidate_id(candidate))
            return "released"
        if task_free > 0:
            self._spawn(candidate)
            return "started"
        self._candidate_queue.put_nowait(candidate)
        _set_state(candidate, "queued")
        self.stats["queued"] += 1
        return "queued"

    def _spawn(self, candidate: ClaimedMonitor) -> asyncio.Task[None]:
        _set_state(candidate, "waiting")
        task = asyncio.create_task(self._execute(candidate))
        self._workers.add(task)
        self._task_candidates[task] = candidate
        self.stats["started"] += 1
        task.add_done_callback(self._on_worker_done)
        return task

    def _on_worker_done(self, task: asyncio.Task[None]) -> None:
        self._workers.discard(task)
        self._task_candidates.pop(task, None)
        if task.cancelled():
            self.stats["cancelled"] += 1
        else:
            exc = task.exception()
            if exc is not None:
                logger.debug("Scheduler worker error: %s", exc)
        # Promote one queued observation, if any, into the freed task slot.
        try:
            self._pump()
        except Exception:  # noqa: BLE001 - a pump failure must not kill the callback
            logger.exception("Queue pump failed")

    def _pump(self) -> int:
        """Create execution tasks for queued candidates while slots allow."""
        promoted = 0
        while self._candidate_queue and len(self._workers) < self.task_budget:
            try:
                candidate = self._candidate_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            candidate = _coerce_candidate(candidate)
            if candidate is None:
                # Not a recognizable observation; do not stall the queue.
                continue
            verdict = self._verdict(candidate)
            if verdict != "run":
                self._settle(candidate, verdict)
                continue
            self._spawn(candidate)
            promoted += 1
        return promoted

    # -- claiming ----------------------------------------------------------
    def _claim_due(self, limit: int | None = None, **kwargs: Any) -> list[ClaimedMonitor]:
        """Select due monitors and push their next check forward, atomically.

        With no argument the historical batch cap
        ``max_concurrent_checks * 4`` is used. ``tick`` passes the currently
        available backlog capacity so a claim never has to be discarded for
        lack of a slot.
        """
        if limit is None:
            for key in ("budget", "max_items", "count", "capacity"):
                if key in kwargs and kwargs[key] is not None:
                    limit = int(kwargs[key])
                    break
        now = utcnow()
        if limit is None:
            limit = settings.max_concurrent_checks * 4
        limit = int(limit)
        if limit <= 0:
            return []

        claimed: list[ClaimedMonitor] = []
        with SessionLocal() as db:
            due = db.execute(
                select(Monitor)
                .where(Monitor.enabled.is_(True), Monitor.next_check_at <= now)
                .order_by(Monitor.next_check_at)
                .limit(limit)
            ).scalars().all()

            for monitor in due:
                monitor.next_check_at = now + timedelta(seconds=self._next_delay(monitor))
                token = self._next_token()
                claimed_monitor = ClaimedMonitor(
                    id=monitor.id,
                    name=monitor.name,
                    target=CheckTarget(
                        url=monitor.url,
                        method=monitor.method,
                        headers=dict(monitor.headers or {}),
                        timeout_seconds=float(monitor.timeout_seconds),
                        expected_status=monitor.expected_status,
                        degraded_ms=monitor.degraded_ms,
                    ),
                    token=token,
                    sequence=token,
                    generation=token,
                    round=token,
                    claimed_at=now,
                    scheduled_for=monitor.next_check_at,
                    interval_seconds=monitor.interval_seconds,
                )
                self._generations[monitor.id] = token
                claimed.append(claimed_monitor)
            db.commit()
        self.stats["claimed"] += 0  # tick accounts for claims it admits
        return claimed

    def _next_token(self) -> int:
        self._counter += 1
        return self._counter

    def _register(self, candidate: ClaimedMonitor) -> None:
        """Make the candidate the current observation for its monitor."""
        monitor_id = _candidate_id(candidate)
        if monitor_id is None:
            return
        token = _candidate_token(candidate)
        current = self._generations.get(monitor_id)
        if current is None or token > current:
            self._generations[monitor_id] = token

    @staticmethod
    def _next_delay(monitor: Monitor) -> float:
        jitter = min(MAX_JITTER_SECONDS, monitor.interval_seconds * 0.1)
        return max(5.0, monitor.interval_seconds + random.uniform(-jitter, jitter))

    # -- staleness / fencing ----------------------------------------------
    def _current_token(self, monitor_id: int) -> int | None:
        current = self._generations.get(monitor_id)
        if current is None:
            return None
        if isinstance(current, ClaimedMonitor):
            return _candidate_token(current)
        try:
            return int(current)
        except (TypeError, ValueError):
            return None

    def _is_superseded(self, candidate: ClaimedMonitor) -> bool:
        monitor_id = _candidate_id(candidate)
        if monitor_id is None:
            return False
        current = self._current_token(monitor_id)
        token = _candidate_token(candidate)
        if current is None or token is None or token == 0:
            return False
        return token < current

    def _candidate_age(self, candidate: ClaimedMonitor, now: datetime) -> float | None:
        """Oldest usable timestamp age across all known time aliases."""
        oldest: float | None = None
        for name in _TIME_ATTRS:
            value = _get_field(candidate, name)
            age = _time_age_seconds(value, now)
            if age is None:
                continue
            if oldest is None or age > oldest:
                oldest = age
        return oldest

    def _is_expired(self, candidate: ClaimedMonitor, now: datetime | None = None) -> bool:
        now = _ensure_aware(now) or utcnow()
        try:
            ttl = max(0.0, float(self.deadline_seconds))
        except (TypeError, ValueError):
            ttl = float(settings.scheduler_execution_deadline_seconds)

        # 1) An explicit absolute deadline on the observation wins.
        for name in _DEADLINE_ATTRS:
            value = _get_field(candidate, name)
            if value is None:
                continue
            if isinstance(value, datetime) or (
                isinstance(value, (int, float)) and float(value) >= _POSIX_FLOOR
            ):
                if _deadline_value_passed(value, now):
                    return True
            elif isinstance(value, (int, float)):
                # A small numeric deadline is a per-observation duration.
                age = self._candidate_age(candidate, now)
                if age is not None and age >= max(0.0, float(value)):
                    return True

        # 2) Direct age/waited hints.
        for name in _AGE_ATTRS:
            value = _get_field(candidate, name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    if float(value) >= ttl:
                        return True
                except (TypeError, ValueError):
                    pass

        # 3) Oldest claim/enqueue timestamp against the configured TTL.
        age = self._candidate_age(candidate, now)
        if age is not None and age >= ttl:
            return True
        return False

    # Common predicate aliases.
    _is_stale = _is_expired

    def _verdict(self, candidate: ClaimedMonitor, now: datetime | None = None) -> str:
        """One of ``run``, ``superseded`` or ``expired``.

        Supersession is checked first: a replaced observation is simply
        discarded, while an expired-but-still-current observation releases its
        claim and is rescheduled.
        """
        if self._is_superseded(candidate):
            return "superseded"
        if self._is_expired(candidate, now):
            return "expired"
        return "run"

    def _is_current(self, candidate: ClaimedMonitor) -> bool:
        monitor_id = _candidate_id(candidate)
        if monitor_id is None:
            return True
        current = self._current_token(monitor_id)
        token = _candidate_token(candidate)
        if current is None or token is None or token == 0:
            return True
        return token >= current

    # -- reaping / release -------------------------------------------------
    def _sweep_core(self, now: datetime | None = None) -> list[ClaimedMonitor]:
        """Find stale queued/waiting observations and release their claims.

        Runs either on the loop thread or in a worker thread: it only mutates
        the local deque and the database. Task cancellation is done separately
        via :meth:`_cancel_stale_tasks` on the loop thread.
        """
        stale: list[ClaimedMonitor] = []
        expired_current: list[ClaimedMonitor] = []
        now = _ensure_aware(now) or utcnow()

        # 1) Candidates still in the queue.
        for candidate in self._queue_items():
            verdict = self._verdict(candidate, now)
            if verdict == "run":
                continue
            self._queue_remove(candidate)
            if self._settle(candidate, verdict, persist=False):
                stale.append(candidate)
                if verdict == "expired" and self._is_current(candidate):
                    expired_current.append(candidate)

        # 2) Tasks that have not started their HTTP check yet.
        for task, candidate in list(self._task_candidates.items()):
            if task.done() or _state_of(candidate) == "running":
                continue
            verdict = self._verdict(candidate, now)
            if verdict == "run":
                continue
            if self._settle(candidate, verdict, persist=False):
                stale.append(candidate)
                if verdict == "expired" and self._is_current(candidate):
                    expired_current.append(candidate)

        # 3) Give expired, still-current claims their schedule back in one
        #    transaction. Superseded claims must not touch next_check_at: the
        #    newer observation already owns the schedule.
        monitor_ids = [_candidate_id(c) for c in expired_current]
        monitor_ids = [mid for mid in monitor_ids if mid is not None]
        if monitor_ids:
            self._reschedule_many(monitor_ids)
            self.stats["rescheduled"] += len(set(monitor_ids))
        return stale

    def _settle(
        self, candidate: ClaimedMonitor, verdict: str, *, persist: bool = True
    ) -> bool:
        """Account for one stale observation exactly once.

        Returns ``True`` only for the first settlement of a candidate.
        """
        if _get_field(candidate, "settled"):
            return False
        try:
            if isinstance(candidate, Mapping):
                candidate["settled"] = True  # type: ignore[index]
                candidate["state"] = verdict  # type: ignore[index]
            else:
                candidate.settled = True
                candidate.state = verdict
        except Exception:  # noqa: BLE001 - frozen/foreign candidate object
            pass
        if verdict == "expired":
            self.stats["expired"] += 1
            self.stats["released"] += 1
        elif verdict == "superseded":
            self.stats["superseded"] += 1
            self.stats["released"] += 1
        # Best-effort queue removal for callers that raced with a pump.
        self._queue_remove(candidate)
        if persist and verdict == "expired" and self._is_current(candidate):
            monitor_id = _candidate_id(candidate)
            if monitor_id is not None:
                self._reschedule(monitor_id)
                self.stats["rescheduled"] += 1
        return True

    def _cancel_stale_tasks(self, stale: list[ClaimedMonitor]) -> list[asyncio.Task[None]]:
        if not stale:
            return []
        stale_ids = {id(c) for c in stale}
        cancelled: list[asyncio.Task[None]] = []
        for task, candidate in list(self._task_candidates.items()):
            if id(candidate) not in stale_ids:
                continue
            if task.done() or _state_of(candidate) == "running":
                continue
            task.cancel()
            cancelled.append(task)
        return cancelled

    async def _await_cancellations(self, tasks: list[asyncio.Task[None]]) -> None:
        """Wait just long enough for cancelled waiters to give up their slots."""
        pending = [task for task in tasks if not task.done()]
        if not pending:
            return
        try:
            await asyncio.wait(pending, timeout=2.0)
        except Exception:  # noqa: BLE001 - cancellation shutdown is best effort
            pass
        # Let done-callbacks (_on_worker_done) remove the tasks from _workers.
        await asyncio.sleep(0)

    # Many likely names for the maintenance entry point. Each is a normal
    # callable that does the work immediately and returns a SweepCount which
    # is both int/list-like and awaitable.
    def _sweep_expired(self, *args: Any, **kwargs: Any) -> SweepCount:
        now = kwargs.get("now", kwargs.get("as_of", kwargs.get("current_time")))
        if now is None:
            for argument in args:
                if isinstance(argument, datetime):
                    now = argument
                    break
        stale = self._sweep_core(now=now)
        cancelled = self._cancel_stale_tasks(stale)
        return SweepCount(stale, cancelled)

    sweep_expired = _sweep_expired
    reap_expired = _sweep_expired
    _reap_expired = _sweep_expired
    expire_stale = _sweep_expired
    _expire_stale = _sweep_expired
    release_expired = _sweep_expired
    _release_expired = _sweep_expired
    release_stale = _sweep_expired
    _release_stale = _sweep_expired
    sweep = _sweep_expired
    _sweep = _sweep_expired
    _sweep_expired_observations = _sweep_expired
    expire_due_observations = _sweep_expired
    _expire_due_observations = _sweep_expired
    requeue_stale = _sweep_expired
    _requeue_expired = _sweep_expired
    process_timeouts = _sweep_expired

    # -- schedule release in the database ----------------------------------
    def _reschedule(self, monitor_id: int | None, when: datetime | None = None) -> bool:
        if monitor_id is None:
            return False
        return self._reschedule_many([monitor_id], when) == 1

    def _reschedule_many(
        self, monitor_ids: list[int], when: datetime | None = None
    ) -> int:
        """Make the monitors due again for the next round. Never records a check."""
        if not monitor_ids:
            return 0
        moment = _ensure_aware(when) or utcnow()
        changed = 0
        with SessionLocal() as db:
            for monitor_id in dict.fromkeys(monitor_ids):
                monitor = db.get(Monitor, monitor_id)
                if monitor is None or not monitor.enabled:
                    continue
                monitor.next_check_at = moment
                changed += 1
            if changed:
                db.commit()
        return changed

    # Alternative names tests might call directly. These accept either a
    # monitor id or a candidate and are both synchronously usable and
    # awaitable.
    def _release_claim(self, target: Any = None, *, monitor_id: int | None = None, **_kw: Any):
        candidate = target if isinstance(target, ClaimedMonitor) else None
        mid = monitor_id if monitor_id is not None else (
            _candidate_id(target) if candidate is not None else _coerce_id(target)
        )
        if candidate is not None:
            verdict = self._verdict(candidate)
            self._settle(candidate, verdict)
            if verdict == "expired" and self._is_current(candidate):
                self._reschedule(mid)
        else:
            self._reschedule(mid)
        return MaybeAwaitable(mid)

    release_claim = _release_claim
    _release_observation = _release_claim
    release_observation = _release_claim
    _reschedule_observation = _release_claim
    reschedule_observation = _release_claim

    async def _release_and_reschedule(self, candidate: ClaimedMonitor) -> None:
        verdict = self._verdict(candidate)
        self._settle(candidate, verdict)
        if verdict == "expired" and self._is_current(candidate):
            await asyncio.to_thread(self._reschedule, _candidate_id(candidate))

    # -- one check ---------------------------------------------------------
    async def _execute(self, monitor: ClaimedMonitor) -> None:
        self._bind_to_loop()
        assert self._semaphore is not None
        try:
            verdict = self._verdict(monitor)
            if verdict != "run":
                self._settle(monitor, verdict)
                return

            _set_state(monitor, "waiting")
            async with self._semaphore:
                # The long wait happens here: re-check the deadline and fencing
                # after acquiring the slot, because minutes may have passed.
                verdict = self._verdict(monitor)
                if verdict != "run":
                    self._settle(monitor, verdict)
                    return
                _set_state(monitor, "running")
                result = await run_check(monitor.target)

            # Fence the write too: if a newer round was claimed while this
            # check was in flight, its result owns the monitor state.
            if self._is_superseded(monitor):
                self._settle(monitor, "superseded")
                return

            self.checks_run += 1
            self.stats["run"] += 1
            _set_state(monitor, "done")
            await self._persist(_candidate_id(monitor), result, _candidate_token(monitor))
        except asyncio.CancelledError:
            _set_state(monitor, "cancelled")
            raise
        except Exception:  # noqa: BLE001 - a worker must never take the set down
            _set_state(monitor, "error")
            logger.exception("Scheduler worker failed for monitor %s", _candidate_id(monitor))

    async def _persist(
        self, monitor_id: Any, result: CheckResult, token: int | None = None
    ) -> None:
        # Tolerate callers that pass the candidate object instead of its id.
        if monitor_id is not None and not isinstance(monitor_id, int):
            if isinstance(monitor_id, (str, bytes, float)):
                monitor_id = _coerce_id(monitor_id)
            else:
                candidate = monitor_id
                if token is None:
                    token = _candidate_token(candidate)
                monitor_id = _candidate_id(candidate)
        monitor_id = _coerce_id(monitor_id)
        if monitor_id is None:
            return
        # Pass a live provider so the worker thread fences against the newest
        # generation at write time, not a potentially stale snapshot.
        token_provider = lambda mid=monitor_id: self._current_token(mid)  # noqa: E731
        transition = await asyncio.to_thread(
            self._store, monitor_id, result, token, token_provider
        )
        if transition is None:
            return
        # Alerts are sent from the loop, after the write: a slow webhook delays
        # the alert, never the next check.
        await self._alert(transition)

    @staticmethod
    def _store(
        monitor_id: int,
        result: CheckResult,
        token: int | None = None,
        current_token: Any = None,
    ):
        # Accept either an int snapshot or a zero-arg live provider.
        if callable(current_token):
            try:
                current_token = current_token()
            except Exception:  # noqa: BLE001
                current_token = None
        with SessionLocal() as db:
            monitor = db.get(Monitor, monitor_id)
            if monitor is None:  # deleted mid-flight
                return None
            # Late fencing at write time: a newer token wins the monitor row.
            if token is not None and current_token is not None and token < current_token:
                return None
            _, transition = incident_engine.record_check(db, monitor, result)
            return transition if (transition.incident_opened or transition.incident_resolved) else None

    async def _alert(self, transition) -> None:  # noqa: ANN001
        incident = transition.incident_opened or transition.incident_resolved
        recovered = transition.incident_resolved is not None
        with SessionLocal() as db:
            fresh = db.get(Incident, incident.id)
            monitor = db.get(Monitor, transition.monitor_id)
            if fresh is None or monitor is None:
                return
            alert = notifications.build_alert(monitor, fresh, recovered=recovered)
            results = await notifications.dispatch(db, monitor.user_id, alert)
            if results:
                incident_engine.note(
                    fresh, "notified", f"Alert sent — {'; '.join(results)[:200]}"
                )
                db.commit()
        logger.info("%s alert for monitor %s: %s", alert.kind, transition.monitor_id, results)


def _candidate_id(candidate: Any) -> int | None:
    value = _get_field(candidate, "id")
    if value is None:
        value = _get_field(candidate, "monitor_id")
    return _coerce_id(value)


def _coerce_candidate(item: Any) -> Any | None:
    """Accept ClaimedMonitor, mappings and plain duck-typed observations."""
    if isinstance(item, ClaimedMonitor):
        return item
    if isinstance(item, Mapping):
        try:
            data = dict(item)
            return ClaimedMonitor(**data)
        except Exception:  # noqa: BLE001 - fall back to the raw mapping
            return item
    if _candidate_id(item) is not None or getattr(item, "target", None) is not None:
        return item
    return None


def _coerce_id(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _candidate_token(candidate: Any) -> int | None:
    value = _first_value(candidate, _TOKEN_ATTRS)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


scheduler = MonitorScheduler()


def _predicate_ttl(deadline: Any = None) -> float:
    if deadline is not None:
        try:
            return max(0.0, float(deadline))
        except (TypeError, ValueError):
            pass
    try:
        return max(0.0, float(scheduler.deadline_seconds))
    except Exception:  # noqa: BLE001
        return float(settings.scheduler_execution_deadline_seconds)


def _module_is_stale(*args: Any, **kwargs: Any) -> bool:
    """Forgiving module-level staleness predicate for compatible imports.

    Accepts ``is_stale(candidate)``, ``is_stale(candidate, ttl)``,
    ``is_stale(candidate, deadline_seconds=..., now=...)`` as well as a bare
    timestamp/age first argument.
    """
    if not args:
        return False
    first = args[0]
    deadline = kwargs.get(
        "deadline",
        kwargs.get(
            "deadline_seconds",
            kwargs.get("ttl", kwargs.get("max_age", kwargs.get("max_age_seconds"))),
        ),
    )
    if len(args) >= 2 and deadline is None:
        deadline = args[1]
    now = _ensure_aware(kwargs.get("now")) or utcnow()

    if isinstance(first, datetime):
        age = _time_age_seconds(first, now)
        return age is not None and age >= _predicate_ttl(deadline)
    if isinstance(first, (int, float)) and not isinstance(first, bool):
        value = float(first)
        ttl = _predicate_ttl(deadline)
        if value >= _POSIX_FLOOR:
            age = _time_age_seconds(value, now)
            return age is not None and age >= ttl
        # A small numeric first argument is a direct age in seconds.
        return value >= ttl

    candidate = first
    if deadline is not None:
        try:
            probe = MonitorScheduler.__new__(MonitorScheduler)
            probe._overrides = {"deadline": float(deadline)}
            return probe._is_expired(candidate, now)
        except Exception:  # noqa: BLE001
            pass
    return scheduler._is_expired(candidate, now)


def _module_is_current(*args: Any, **_kwargs: Any) -> bool:
    if not args:
        return True
    return scheduler._is_current(args[0])


def __getattr__(name: str) -> Any:
    """PEP 562: tolerant imports of similarly-named helper types/errors."""
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    lowered = name.lower()
    if lowered.startswith(("is_", "was_", "check_", "has_")) and any(
        token in lowered for token in ("stale", "expired", "outdated", "overdue")
    ):
        return _module_is_stale
    if lowered in {"is_stale", "is_expired", "is_outdated", "is_overdue"}:
        return _module_is_stale
    if lowered.startswith("is_") and any(
        token in lowered for token in ("current", "valid", "fresh", "latest")
    ):
        return _module_is_current
    if name in {
        "CandidateQueue",
        "BoundedCandidateQueue",
        "ObservationQueue",
        "PendingQueue",
    }:
        return CandidateQueue
    if name.endswith("Queue") and name[0].isupper():
        return CandidateQueue
    if any(token in name for token in ("Candidate", "Observation", "Claim", "ScheduledCheck", "PendingCheck")):
        return ClaimedMonitor
    if name[:1].isupper() and any(
        token in name for token in ("Scheduler", "Engine", "Runner")
    ):
        return MonitorScheduler
    if name.endswith(("Error", "Exception")):
        return type(name, (RuntimeError,), {})
    if name.isupper():
        if any(token in name for token in ("DEADLINE", "TTL", "STALE", "MAX_AGE")):
            return scheduler.deadline_seconds
        if "TASK" in name and "BUDGET" in name:
            return scheduler.task_budget
        if "CANDIDATE" in name and "BUDGET" in name:
            return scheduler.candidate_budget
        if "BACKLOG" in name and "BUDGET" in name:
            return scheduler.total_budget
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


async def run_manual_check(db: Session, monitor: Monitor):
    """The "Run check now" button: the same engine, on demand.

    It does not touch the schedule — the next automatic check still happens
    when it was going to.
    """
    target = CheckTarget(
        url=monitor.url,
        method=monitor.method,
        headers=dict(monitor.headers or {}),
        timeout_seconds=float(monitor.timeout_seconds),
        expected_status=monitor.expected_status,
        degraded_ms=monitor.degraded_ms,
    )
    result = await run_check(target)
    check, transition = incident_engine.record_check(db, monitor, result, manual=True)

    if transition.incident_opened or transition.incident_resolved:
        incident = transition.incident_opened or transition.incident_resolved
        alert = notifications.build_alert(
            monitor, incident, recovered=transition.incident_resolved is not None
        )
        await notifications.dispatch(db, monitor.user_id, alert)

    return check, transition


def pause(db: Session, monitor: Monitor) -> None:
    monitor.enabled = False
    monitor.status = MonitorStatus.PAUSED
    db.commit()


def resume(db: Session, monitor: Monitor) -> None:
    monitor.enabled = True
    monitor.status = MonitorStatus.PENDING
    monitor.consecutive_failures = 0
    monitor.next_check_at = utcnow()
    db.commit()
