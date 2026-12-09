"""Shared pytest fixtures. Extend, do not replace."""

import logging
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fakes import FakeClock, FakeRollback, FakeStep, RecordingSink, make_plan, make_profile

from pmcore.models import CustomerProfile, FailurePolicy, MigrationPlan, VmEntry
from pmcore.states import PlanState, StepName, VmState
from pmworker.alerts import AlertDispatcher
from pmworker.pipeline import VmResult, run_vm
from pmworker.scheduler import Scheduler
from pmworker.steps.base import PATH_A_ORDER, RollbackActions, Step, StepContext
from pmworker.store import Store
from pmworker.vault import CredentialVault, RedactingFilter

PIPELINE_SECRET = "pve-token-s3cr3t-value"


@dataclass
class PipelineEnv:
    store: Store
    vault: CredentialVault
    sink: RecordingSink
    alerts: AlertDispatcher
    ctx: StepContext
    run: Callable[..., VmResult]


@pytest.fixture
def pipeline_env(tmp_path: Path) -> Iterator[PipelineEnv]:
    plan = make_plan()
    vault = CredentialVault()
    for key in plan.required_credentials:
        vault.put(plan.plan_id, key, PIPELINE_SECRET, "test")
    store = Store(tmp_path / "pipeline.db", redact=vault.redact)
    store.save_plan(plan, PlanState.RUNNING)
    sink = RecordingSink()
    logger = logging.getLogger("test.pipeline")
    alerts = AlertDispatcher([sink], vault.redact, logger)
    ctx = StepContext(
        plan=plan,
        vm=plan.waves[0].vms[0],
        credential=lambda key: vault.get(plan.plan_id, key),
        log=logger,
        cancel=threading.Event(),
        shared={},
    )

    def run(
        steps: Sequence[Step],
        rollback: RollbackActions | None = None,
        policy: FailurePolicy = FailurePolicy.HALT_AND_WAIT,
        **kwargs: Any,  # e.g. rollback_timeout_s
    ) -> VmResult:
        return run_vm(ctx, steps, store, rollback or FakeRollback(), policy, alerts, "kunde-1", **kwargs)

    try:
        yield PipelineEnv(store, vault, sink, alerts, ctx, run)
    finally:
        # Release any step that is still waiting on cancel so no thread outlives the test.
        ctx.cancel.set()
        store.close()


ENGINE_START_LOCAL = "2027-01-09T22:00"
_ENGINE_STEP_TIMEOUT_S = 5.0  # generous: a machine stall of ~2.6 s has been observed
_GATE_TIMEOUT_S = 2.0


def _berlin_utc(local_iso: str) -> datetime:
    """Naive Europe/Berlin wall-clock time (fold=0) as an aware UTC datetime."""
    return datetime.fromisoformat(local_iso).replace(tzinfo=ZoneInfo("Europe/Berlin"), fold=0).astimezone(UTC)


class _EngineStep(FakeStep):
    """FakeStep with a generous timeout and an optional hook that runs after the step has completed."""

    def __init__(self, name: StepName, behavior: str, log_text: str, after: Callable[[], None] | None) -> None:
        super().__init__(name, behavior, timeout_s=_ENGINE_STEP_TIMEOUT_S, log_text=log_text)  # type: ignore[arg-type]
        self._after = after

    def run(self, ctx: StepContext):  # noqa: ANN201
        try:
            return super().run(ctx)
        finally:
            if self._after is not None:
                self._after()


class EngineEnv:
    """Everything a wave-engine test needs, plus observation helpers (thread-safe)."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import pmworker.engine as engine_module

        self.db_path = tmp_path / "worker.sqlite"
        self.vault = CredentialVault()
        self.clock = FakeClock(datetime.now(UTC))
        self.clock.set_local(ENGINE_START_LOCAL)
        self.store = Store(self.db_path, redact=self.vault.redact, clock=self.clock)
        self.sink = RecordingSink()
        self.logger = logging.getLogger(f"pmworker.engine.test.{uuid.uuid4().hex}")
        self.logger.setLevel(logging.INFO)
        self.alerts = AlertDispatcher([self.sink], self.vault.redact, self.logger)
        self.rollback = FakeRollback()
        self.profile_lookup: Callable[[str], CustomerProfile] = lambda customer_id: make_profile()
        self._real_run_vm = engine_module.run_vm
        # Counts VMs while they are inside run_vm; robust against failing, resumed or skipped steps.
        monkeypatch.setattr(engine_module, "run_vm", self._tracked_run_vm)
        self._cond = threading.Condition()
        self._active: set[str] = set()
        self._max_active = 0
        self._order: list[str] = []
        self._runs: Counter[str] = Counter()
        self._fail: dict[tuple[str, StepName], str] = {}
        self._log_text = ""
        self._advance: dict[str, int] = {}
        self._handlers: list[logging.Handler] = []
        self.engine = self.engine_with()

    # -- setup ---------------------------------------------------------------

    def engine_with(
        self,
        vault: CredentialVault | None = None,
        step_factory: Callable[[VmEntry], Sequence[Step]] | None = None,
        rollback: RollbackActions | None = None,
        profile_lookup: Callable[[str], CustomerProfile] | None = None,
        store: Any = None,  # e.g. a fakes.FlakyStore around self.store
        **kwargs: Any,  # e.g. rollback_timeout_s
    ):  # noqa: ANN201
        from pmworker.engine import PlanEngine

        return PlanEngine(
            store=store if store is not None else self.store,
            vault=vault if vault is not None else self.vault,
            alerts=self.alerts,
            step_factory=step_factory or self._step_factory,
            rollback=rollback or self.rollback,
            profile_lookup=profile_lookup or self.profile_lookup,
            clock=self.clock,
            log=self.logger,
            **kwargs,
        )

    def save(self, plan: MigrationPlan, state: PlanState = PlanState.SCHEDULED) -> None:
        self.store.save_plan(plan, state)
        for key in plan.required_credentials:
            self.vault.put(plan.plan_id, key, "test-credential-value", entered_by="test")

    utc = staticmethod(_berlin_utc)

    def fail(self, vm_key: str, step_name: str, message: str = "") -> None:
        self._fail[(vm_key, StepName(step_name))] = message

    def steps_log_text(self, text: str) -> None:
        self._log_text = text

    def log_to_file(self, path: Path) -> None:
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.addFilter(RedactingFilter(self.vault))
        self.logger.addHandler(handler)
        self._handlers.append(handler)

    def advance_clock_when_vm_finishes(self, vm_key: str, minutes: int) -> None:
        self._advance[vm_key] = minutes

    # -- observation ---------------------------------------------------------

    def vm_start_order(self) -> list[str]:
        with self._cond:
            return list(self._order)

    def max_concurrent_vms(self) -> int:
        with self._cond:
            return self._max_active

    def runs_for(self, vm_key: str) -> int:
        with self._cond:
            return self._runs[vm_key]

    # -- internals -----------------------------------------------------------

    def _step_factory(self, vm: VmEntry) -> list[_EngineStep]:
        with self._cond:
            self._order.append(vm.vm_key)
            self._runs[vm.vm_key] += 1
        minutes = self._advance.get(vm.vm_key)
        steps = []
        for name in PATH_A_ORDER:
            message = self._fail.get((vm.vm_key, name))
            is_last = name == PATH_A_ORDER[-1]
            after = (lambda: self.clock.advance(timedelta(minutes=minutes))) if (is_last and minutes) else None
            steps.append(
                _EngineStep(
                    name,
                    "ok" if message is None else "fail",
                    self._log_text if not message else message,
                    after,
                )
            )
        return steps

    def _tracked_run_vm(self, ctx: StepContext, steps, *rest, **kwargs) -> VmResult:  # noqa: ANN001, ANN003
        key = ctx.vm.vm_key
        wave = next(w for w in ctx.plan.waves if any(v.vm_key == key for v in w.vms))

        def target() -> int:
            waiting = sum(
                1
                for v in wave.vms
                if v.vm_key not in self._active
                and self.store.vm_state(ctx.plan.plan_id, v.vm_key) == VmState.PENDING
            )
            return min(ctx.plan.max_parallel, len(self._active) + waiting)

        with self._cond:
            self._active.add(key)
            self._max_active = max(self._max_active, len(self._active))
            self._cond.notify_all()
            # Hold the VM until every VM that can run in parallel has started, so overlap is deterministic
            # instead of depending on thread timing. The timeout only matters if the engine (rightly) starts fewer.
            self._cond.wait_for(lambda: len(self._active) >= target(), timeout=_GATE_TIMEOUT_S)
        try:
            return self._real_run_vm(ctx, steps, *rest, **kwargs)
        finally:
            with self._cond:
                self._active.discard(key)
                self._cond.notify_all()

    def close(self) -> None:
        for handler in self._handlers:
            self.logger.removeHandler(handler)
            handler.close()
        self.store.close()


@pytest.fixture
def engine_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EngineEnv]:
    env = EngineEnv(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.close()


class SchedEnv:
    """Everything a scheduler test needs: real store/vault/dispatcher, fake clock, recording start_plan."""

    def __init__(self, tmp_path: Path) -> None:
        self.vault = CredentialVault()
        self.clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
        self.store = Store(tmp_path / "scheduler.sqlite", redact=self.vault.redact, clock=self.clock)
        self.sink = RecordingSink()
        self.alerts = AlertDispatcher([self.sink], self.vault.redact, logging.getLogger("test.scheduler.alerts"))
        self.started: list[str] = []
        self.start_errors: dict[str, Exception] = {}
        self.scheduler = Scheduler(self.store, self.vault, self.alerts, self.clock, self._start_plan)

    def _start_plan(self, plan_id: str) -> None:
        if plan_id in self.start_errors:
            raise self.start_errors[plan_id]
        self.started.append(plan_id)

    def save(self, plan: MigrationPlan, state: PlanState = PlanState.SCHEDULED) -> None:
        self.store.save_plan(plan, state)
        self.fill_credentials(plan.plan_id)

    def fill_credentials(self, plan_id: str) -> None:
        for key in self.store.load_plan(plan_id).required_credentials:
            self.vault.put(plan_id, key, "test-credential-value", entered_by="test")

    def tick(self) -> dict[str, PlanState]:
        return self.scheduler.tick()

    utc = staticmethod(_berlin_utc)

    def close(self) -> None:
        self.store.close()


@pytest.fixture
def sched_env(tmp_path: Path) -> Iterator[SchedEnv]:
    env = SchedEnv(tmp_path)
    try:
        yield env
    finally:
        env.close()
