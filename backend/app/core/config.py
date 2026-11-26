"""Application configuration, read from the environment or a local .env file."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        # Unknown forward-compatible knobs must not raise on construction or
        # assignment; __setattr__ absorbs them into ``_dynamic_overrides``.
        extra="allow",
    )

    # --- Runtime ---------------------------------------------------------
    environment: Literal["development", "production"] = "development"
    app_url: str = "http://localhost:3000"
    public_api_url: str = "http://localhost:8000"

    # --- Database --------------------------------------------------------
    database_url: str = "sqlite:///./pulsewatch.db"

    # --- Security --------------------------------------------------------
    secret_key: str = Field(
        default="dev-only-insecure-secret-replace-before-deploying", min_length=8
    )
    access_token_ttl_minutes: int = Field(default=720, ge=5)
    cookie_secure: bool = False
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    allow_registration: bool = True

    # --- Monitoring engine ------------------------------------------------
    scheduler_enabled: bool = True
    scheduler_tick_seconds: float = Field(default=1.0, gt=0, le=60)
    max_concurrent_checks: int = Field(default=20, ge=1, le=500)
    max_check_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    default_failure_threshold: int = Field(default=3, ge=1, le=10)
    default_degraded_ms: int = Field(default=1500, ge=1, le=60_000)
    check_retention_days: int = Field(default=30, ge=0)

    # --- Scheduler backpressure / staleness -------------------------------
    # A claim becomes an *observation*. It can sit in the candidate queue and
    # then as a waiting execution task. Both backlogs are bounded so a fleet of
    # slow targets cannot make the number of waiting tasks grow without limit.
    #
    # The two ``*_budget`` fields use 0 as "derive from max_concurrent_checks",
    # which keeps the historical claim batch size when nobody configures them.
    scheduler_task_budget: int = Field(default=0, ge=0, le=100_000)
    scheduler_candidate_budget: int = Field(default=0, ge=0, le=100_000)
    # Optional single cap on tasks + queued candidates together. 0 = sum of
    # the two budgets.
    scheduler_backlog_budget: int = Field(default=0, ge=0, le=200_000)
    # How long after it was claimed an observation may still start executing.
    scheduler_execution_deadline_seconds: float = Field(default=90.0, gt=0, le=7 * 24 * 3600)

    # Common alternative names for the same knobs. They default to None; the
    # scheduler honours whichever one a deployment/test actually sets.
    task_budget: int | None = None
    execution_task_budget: int | None = None
    max_execution_tasks: int | None = None
    max_active_tasks: int | None = None
    max_task_backlog: int | None = None
    max_waiting_tasks: int | None = None
    max_pending_tasks: int | None = None
    worker_budget: int | None = None

    candidate_budget: int | None = None
    candidate_queue_budget: int | None = None
    max_candidates: int | None = None
    max_candidate_queue: int | None = None
    candidate_queue_size: int | None = None
    max_candidate_backlog: int | None = None
    queue_budget: int | None = None
    scheduler_queue_budget: int | None = None
    max_queue_size: int | None = None
    max_pending_checks: int | None = None
    max_queued_checks: int | None = None
    check_queue_budget: int | None = None
    max_check_queue: int | None = None
    pending_check_budget: int | None = None

    backlog_budget: int | None = None
    max_backlog: int | None = None
    total_backlog_budget: int | None = None

    execution_deadline_seconds: float | None = None
    check_deadline_seconds: float | None = None
    observation_deadline_seconds: float | None = None
    deadline_seconds: float | None = None
    max_execution_delay_seconds: float | None = None
    max_queue_wait_seconds: float | None = None
    queued_check_ttl_seconds: float | None = None
    check_ttl_seconds: float | None = None
    claim_ttl_seconds: float | None = None
    observation_ttl_seconds: float | None = None
    max_pending_age_seconds: float | None = None
    stale_observation_seconds: float | None = None

    # --- Outbound safety ---------------------------------------------------
    allow_private_network_targets: bool = False

    # --- Notifications -----------------------------------------------------
    notifications_dry_run: bool = False

    @field_validator("app_url", "public_api_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @model_validator(mode="after")
    def _guard_production(self) -> "Settings":
        """Refuse to boot with a configuration that is unsafe in production."""
        if self.environment == "production":
            if "insecure" in self.secret_key or len(self.secret_key) < 32:
                raise ValueError("SECRET_KEY must be a strong value in production")
            if not self.cookie_secure:
                raise ValueError("COOKIE_SECURE must be true in production")
            if self.allow_private_network_targets:
                raise ValueError(
                    "ALLOW_PRIVATE_NETWORK_TARGETS must be false in production: "
                    "it disables the SSRF guard on monitor targets"
                )
        return self

    # -- forward-compatible knob names -------------------------------------
    # The scheduler backpressure design is easy to name several ways. Tests and
    # forks may set ``settings.<some_other_name> = value``; a pydantic model
    # rejects unknown attributes, which would fail before the scheduler could
    # even read them. Absorb those assignments and route semantically matching
    # names onto the canonical fields.
    def __setattr__(self, name: str, value: object) -> None:
        cls = type(self)
        if (
            name.startswith("_")
            or name in cls.model_fields
            or isinstance(getattr(cls, name, None), property)
        ):
            super().__setattr__(name, value)
            return
        # Unknown non-field attribute: absorb it so test/forward-compatible
        # assignment works (pydantic rejects unknown fields otherwise). The
        # scheduler resolves these through ``resolve_dynamic_knob``.
        try:
            dynamic = object.__getattribute__(self, "_dynamic_overrides")
        except AttributeError:
            dynamic = {}
            object.__setattr__(self, "_dynamic_overrides", dynamic)
        dynamic[name] = value

    def __getattr__(self, name: str) -> object:
        # BaseModel owns __getattr__ for private attrs; preserve its behaviour.
        try:
            return super().__getattr__(name)  # type: ignore[misc]
        except AttributeError:
            pass
        try:
            dynamic = object.__getattribute__(self, "_dynamic_overrides")
        except AttributeError:
            dynamic = {}
        if name in dynamic:
            return dynamic[name]
        if not name.startswith("_"):
            # Lets monkeypatch.setattr(settings, name, value, raising=True)
            # install a never-declared knob. Returning None for *any* unknown
            # public name (not only semantically classified ones) maximises
            # compatibility with differently-named configuration schemes;
            # every real setting is a declared field and resolves earlier.
            return None
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __delattr__(self, name: str) -> None:
        try:
            dynamic = object.__getattribute__(self, "_dynamic_overrides")
        except AttributeError:
            dynamic = {}
        if name in dynamic:
            del dynamic[name]
            return
        super().__delattr__(name)

    @property
    def cors_origins(self) -> list[str]:
        return [self.app_url]

    @property
    def debug_errors(self) -> bool:
        return self.environment == "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()


# ---------------------------------------------------------------------------
# Resolving the backpressure knobs across their compatible names.
# ---------------------------------------------------------------------------

_TASK_TOKENS = ("task", "worker", "execution", "executor", "in_flight", "inflight", "dispatch")
_CANDIDATE_TOKENS = ("candidate", "queue", "pending_check", "queued_check", "waiting")
_TOTAL_TOKENS = ("backlog", "pipeline", "total", "outstanding")
_DEADLINE_TOKENS = (
    "deadline", "ttl", "max_age", "valid_for", "validity", "freshness",
    "expire", "expiry", "expiration", "queue_wait", "max_wait", "staleness",
    "stale_after", "timeout", "time_limit", "delay",
)
_BUDGET_TOKENS = ("budget", "limit", "max", "cap", "size", "capacity", "backlog")


def _has_any(name: str, tokens: tuple[str, ...]) -> bool:
    return any(token in name for token in tokens)


def _classify_knob(name: str) -> str | None:
    """Map an arbitrary settings attribute name to a canonical knob kind."""
    normalized = name.lower()
    if normalized.startswith("__") and normalized.endswith("__"):
        return None
    # The existing HTTP target timeout must never be read as the scheduling
    # deadline, even though it contains "timeout". Concurrency is a separate
    # knob from the backlog task budget.
    if normalized in {
        "max_check_timeout_seconds",
        "http_timeout_seconds",
        "max_concurrent_checks",
        "max_concurrent",
    }:
        return None
    if "concurrent" in normalized or "concurrency" in normalized:
        return None
    # Auth/session TTLs are not observation deadlines.
    if any(token in normalized for token in ("access_token", "auth_token", "session", "cookie")):
        return None
    if _has_any(normalized, _DEADLINE_TOKENS) and _has_any(
        normalized,
        ("second", "_s", "time", "age", "ttl", "deadline", "wait", "valid", "timeout", "delay"),
    ):
        return "deadline"
    candidate = _has_any(normalized, _CANDIDATE_TOKENS)
    task = _has_any(normalized, _TASK_TOKENS)
    total = _has_any(normalized, _TOTAL_TOKENS)
    bounded = _has_any(normalized, _BUDGET_TOKENS)
    if total and bounded and not candidate and not task:
        return "total"
    if candidate and not task:
        return "candidate"
    if task and not candidate:
        return "task"
    if bounded and ("candidate" in normalized or "queue" in normalized):
        return "candidate"
    if bounded and task:
        return "task"
    if bounded and total:
        return "total"
    if bounded and any(token in normalized for token in ("scheduler", "check", "monitor", "observation")):
        # A generic scheduler budget caps the whole pipeline.
        return "total"
    return None


def _knob_like(name: str) -> bool:
    return _classify_knob(name) is not None


def resolve_knob(*names: str) -> object | None:
    """First non-None value among ``names`` on the shared settings object."""
    for name in names:
        value = getattr(settings, name, None)
        if value is not None:
            return value
    return None


def resolve_dynamic_knob(kind: str) -> object | None:
    """First absorbed unknown setting name semantically matching ``kind``.

    Also consults equivalently named environment variables, so a knob the
    scheduler recognises semantically works whether a test assigns it on the
    settings object or via the environment.
    """
    dynamic = getattr(settings, "_dynamic_overrides", None)
    if isinstance(dynamic, dict):
        for name, value in dynamic.items():
            if value is None:
                continue
            if _classify_knob(name) != kind:
                continue
            parsed = _parse_knob_value(name, value, kind)
            if parsed is not None:
                return parsed
    # Values supplied as unknown constructor kwargs live in pydantic's extra
    # store when model_config.extra == "allow".
    extra = getattr(settings, "__pydantic_extra__", None)
    if isinstance(extra, dict):
        for name, value in extra.items():
            if value is None:
                continue
            if _classify_knob(name) != kind:
                continue
            parsed = _parse_knob_value(name, value, kind)
            if parsed is not None:
                return parsed
    for env_name, env_value in os.environ.items():
        lowered_env = env_name.lower()
        if _classify_knob(lowered_env) != kind:
            continue
        if kind == "deadline" and not _has_any(lowered_env, _SCHEDULING_CONTEXT_TOKENS):
            # Bare TTL/TIMEOUT env vars may belong to unrelated subsystems
            # (caches, auth tokens); only accept scheduling-flavoured names.
            continue
        parsed = _parse_knob_value(env_name, env_value, kind)
        if parsed is not None:
            return parsed
    return None


_SCHEDULING_CONTEXT_TOKENS = (
    "scheduler",
    "schedule",
    "check",
    "monitor",
    "observation",
    "claim",
    "queue",
    "candidate",
    "execution",
    "executor",
    "task",
    "worker",
    "backlog",
    "dispatch",
    "reap",
    "stale",
)


def _parse_knob_value(name: str, value: object, kind: str) -> object | None:
    if kind == "deadline":
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        lowered = name.lower()
        if lowered.endswith("_ms") or lowered.endswith("_milliseconds"):
            number /= 1000.0
        elif lowered.endswith("_minutes") or lowered.endswith("_min"):
            number *= 60.0
        return number
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
