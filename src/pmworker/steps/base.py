"""Step contract: every migration step implements probe() and run()."""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from pmcore.models import MigrationPlan, VmEntry
from pmcore.states import StepName
from pmworker.vault import Secret


class ProbeResult(StrEnum):
    DONE = "DONE"
    NOT_DONE = "NOT_DONE"
    UNKNOWN = "UNKNOWN"


@dataclass
class StepOutcome:
    ok: bool
    message: str = ""
    needs_rework: bool = False
    # Stored (redacted) with the step and merged into ctx.shared, also when a plan resumes after a restart.
    # Must be JSON-serializable.
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class StepContext:
    plan: MigrationPlan
    vm: VmEntry
    credential: Callable[[str], Secret]
    log: logging.Logger
    cancel: threading.Event
    # Data passed between the steps of one VM, e.g. the IP configuration read from the guest.
    shared: dict[str, Any]


@runtime_checkable
class Step(Protocol):
    name: StepName
    timeout_s: float

    def probe(self, ctx: StepContext) -> ProbeResult:
        """Has the step's effect already occurred? Called after a crash for a step in state RUNNING."""
        ...

    def run(self, ctx: StepContext) -> StepOutcome:
        """Execute the step. Must check ctx.cancel regularly and return promptly once it is set."""
        ...


@runtime_checkable
class RollbackActions(Protocol):
    def stop_and_detach_new(self, ctx: StepContext) -> None: ...

    def start_source(self, ctx: StepContext) -> None: ...


PATH_A_ORDER: tuple[StepName, ...] = (
    StepName.PRECHECK,
    StepName.GUEST_PREP,
    StepName.SHUTDOWN_SOURCE,
    StepName.TRANSFER,
    StepName.CREATE_VM,
    StepName.DRIVER_FALLBACK,
    StepName.FIRST_BOOT,
    StepName.VERIFY,
)
