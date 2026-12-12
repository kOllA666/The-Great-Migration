"""Shared state enums for plans, VMs and migration steps."""

from enum import StrEnum


class PlanState(StrEnum):
    DRAFT = "DRAFT"
    SCHEDULED = "SCHEDULED"
    WAITING_FOR_CREDENTIALS = "WAITING_FOR_CREDENTIALS"
    RUNNING = "RUNNING"
    HALTED = "HALTED"
    PAUSED_WINDOW_END = "PAUSED_WINDOW_END"
    START_MISSED = "START_MISSED"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


# German labels for admin-facing texts (PRTG text, error messages). API fields carry the enum value instead.
PLAN_STATE_LABELS: dict[PlanState, str] = {
    PlanState.DRAFT: "Entwurf",
    PlanState.SCHEDULED: "geplant",
    PlanState.WAITING_FOR_CREDENTIALS: "wartet auf Zugangsdaten",
    PlanState.RUNNING: "läuft",
    PlanState.HALTED: "angehalten",
    PlanState.PAUSED_WINDOW_END: "pausiert (Fenster zu Ende)",
    PlanState.START_MISSED: "Start verpasst",
    PlanState.DONE: "fertig",
    PlanState.CANCELLED: "abgebrochen",
}


class VmState(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    DONE_WITH_REWORK = "DONE_WITH_REWORK"
    FAILED = "FAILED"
    NEEDS_ADMIN = "NEEDS_ADMIN"


class StepName(StrEnum):
    PRECHECK = "PRECHECK"
    GUEST_PREP = "GUEST_PREP"
    SHUTDOWN_SOURCE = "SHUTDOWN_SOURCE"
    TRANSFER = "TRANSFER"
    CREATE_VM = "CREATE_VM"
    DRIVER_FALLBACK = "DRIVER_FALLBACK"
    FIRST_BOOT = "FIRST_BOOT"
    VERIFY = "VERIFY"


class StepStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
