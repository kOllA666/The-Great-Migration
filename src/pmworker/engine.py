"""Wave engine: runs a migration plan wave by wave with bounded parallelism.

Safety rules (spec 7.3, 7.4, 7.7):
- A VM stored as FAILED or NEEDS_ADMIN is never started automatically; the plan halts instead.
- The end of the maintenance window is checked before every single VM; running VMs are never cut off.
- After a worker restart nothing is rolled back: recover_after_restart only parks RUNNING plans (and SCHEDULED
  plans that need credentials) until the credentials are entered again, and alerts plans that already wait for
  them. It has no access to RollbackActions.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

from pmcore.models import CustomerProfile, MigrationPlan, VmEntry, started_in_current_window
from pmcore.states import PlanState, VmState
from pmworker.alerts import Alert, AlertDispatcher, AlertEvent
from pmworker.clock import Clock
from pmworker.pipeline import VmResult, run_vm
from pmworker.steps.base import RollbackActions, Step, StepContext
from pmworker.store import Store
from pmworker.vault import CredentialVault

# run() does nothing for these plans. START_MISSED never runs late (spec 7.7).
_REFUSED_STATES = frozenset(
    {PlanState.DRAFT, PlanState.DONE, PlanState.CANCELLED, PlanState.START_MISSED}
)
_VM_NEEDS_HUMAN = frozenset({VmState.FAILED, VmState.NEEDS_ADMIN})
_VM_FINISHED = frozenset({VmState.DONE, VmState.DONE_WITH_REWORK})
_WINDOW_ENDED_MESSAGE = "Wartungsfenster beendet"
_UNKNOWN_CUSTOMER = "?"  # used in alerts when the stored plan cannot be loaded


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class _Progress:
    """What happened during one run(); only touched from the engine thread."""

    def __init__(self) -> None:
        self.failure: Alert | None = None  # first failure, already redacted
        self.window_ended = False

    @property
    def stop(self) -> bool:
        return self.failure is not None or self.window_ended


class PlanEngine:
    def __init__(
        self,
        store: Store,
        vault: CredentialVault,
        alerts: AlertDispatcher,
        step_factory: Callable[[VmEntry], Sequence[Step]],
        rollback: RollbackActions,
        profile_lookup: Callable[[str], CustomerProfile],
        clock: Clock,
        log: logging.Logger,
        rollback_timeout_s: float = 300.0,
    ) -> None:
        self._store = store
        self._vault = vault
        self._alerts = alerts
        self._step_factory = step_factory
        self._rollback = rollback
        self._profile_lookup = profile_lookup
        self._clock = clock
        self._log = log
        self._rollback_timeout_s = rollback_timeout_s
        self._active: set[str] = set()
        self._active_lock = threading.Lock()

    # -- public ----------------------------------------------------------------

    def run(self, plan_id: str) -> PlanState:
        """Run (or resume) the plan and return its state afterwards. Never raises.

        Refused plans (see _REFUSED_STATES, or the same plan already running here) are returned unchanged.
        If even the refusal check or the halt fails (store broken), HALTED is returned without a write (R43).
        """
        with self._active_lock:
            already_running = plan_id in self._active
            self._active.add(plan_id)
        if already_running:
            self._log.warning("Plan %s läuft bereits in dieser Engine, zweiter Start abgelehnt.", plan_id)
            try:
                return self._store.plan_state(plan_id)
            except Exception as exc:  # noqa: BLE001 - run() never raises
                self._log_internal_error(plan_id, exc)
                return PlanState.HALTED
        try:
            return self._run(plan_id)
        except Exception as exc:  # noqa: BLE001 - run() never raises
            self._log_internal_error(plan_id, exc)
            return PlanState.HALTED
        finally:
            with self._active_lock:
                self._active.discard(plan_id)

    # -- plan level ------------------------------------------------------------

    def _run(self, plan_id: str) -> PlanState:
        # A failing refusal check propagates to run(), which returns HALTED without writing.
        state = self._store.plan_state(plan_id)
        if state in _REFUSED_STATES:
            self._log.warning("Plan %s im Zustand %s wird nicht gestartet.", plan_id, state)
            return state
        customer_id = _UNKNOWN_CUSTOMER
        # Everything after the refusal check is covered (R43): an error before the first state write must not
        # leave the plan SCHEDULED without an alert.
        try:
            plan = self._store.load_plan(plan_id)
            customer_id = plan.customer_id
            missing = self._vault.missing(plan_id, plan.required_credentials)
            if missing:
                if self._wait_for_credentials(plan, state, missing):
                    return PlanState.WAITING_FOR_CREDENTIALS
            elif self._enter_running(plan, state):
                return self._execute(plan)
        except Exception as exc:  # noqa: BLE001 - the plan must never stay RUNNING
            return self._halt_unexpected(plan_id, customer_id, exc)
        # Lost a compare-and-set (e.g. an admin cancelled the plan meanwhile): nothing was written. Read outside
        # the try: if the read fails, run() returns HALTED without writing over the admin's state.
        return self._store.plan_state(plan_id)

    def _wait_for_credentials(self, plan: MigrationPlan, from_state: PlanState, missing: list[str]) -> bool:
        """Park the plan only if the stored state is still ``from_state``. False: lost, nothing written, no alert."""
        message = f"Zugangsdaten fehlen: {', '.join(missing)}. Plan wartet auf Eingabe."
        alert = Alert(AlertEvent.WAITING_FOR_CREDENTIALS, plan.customer_id, plan.plan_id, message=message)
        with self._alerts.emit_after_writes(alert, self._log) as writes:
            if not self._store.transition_plan(plan.plan_id, {from_state}, PlanState.WAITING_FOR_CREDENTIALS):
                writes.skip()
                self._log.warning(
                    "Plan %s hat seinen Zustand inzwischen geändert, Warten auf Zugangsdaten entfällt.", plan.plan_id
                )
                return False
            self._store.append_event(plan.plan_id, "waiting_for_credentials", message)
        return True

    def _enter_running(self, plan: MigrationPlan, from_state: PlanState) -> bool:
        """Enter RUNNING only if the stored state is still ``from_state``. False: lost, nothing written, no alert."""
        count = sum(len(wave.vms) for wave in plan.waves)
        # mark_started always overwrites, so only call it for a fresh start. A started_at from an earlier window
        # (plan rescheduled via save_plan) does not count; the scheduler classifies resumes by the same predicate.
        fresh = not started_in_current_window(plan, self._store.started_at(plan.plan_id))
        if fresh:
            message = f"Plan gestartet: {count} VMs in {len(plan.waves)} Wellen."
            kind = "plan_started"
        else:
            message = f"Plan fortgesetzt: {count} VMs in {len(plan.waves)} Wellen."
            kind = "plan_resumed"
        alert = Alert(AlertEvent.PLAN_STARTED, plan.customer_id, plan.plan_id, message=message)
        with self._alerts.emit_after_writes(alert, self._log) as writes:
            if not self._store.transition_plan(plan.plan_id, {from_state}, PlanState.RUNNING):
                writes.skip()
                self._log.warning("Plan %s hat seinen Zustand inzwischen geändert, Start entfällt.", plan.plan_id)
                return False
            if fresh:
                self._store.mark_started(plan.plan_id, self._clock.now())
            self._store.append_event(plan.plan_id, kind, message)
        return True

    def _execute(self, plan: MigrationPlan) -> PlanState:
        policy = self._profile_lookup(plan.customer_id).failure_policy
        progress = _Progress()
        with ThreadPoolExecutor(max_workers=plan.max_parallel, thread_name_prefix=f"vm-{plan.plan_id}") as pool:
            for index, wave in enumerate(plan.waves):
                self._run_wave(pool, plan, index, policy, progress)
                if progress.stop:
                    break
        # The pool has been joined: every started VM has finished.
        if progress.failure is not None:
            return self._finish(PlanState.HALTED, progress.failure)
        if progress.window_ended:
            open_vms = sum(
                1
                for wave in plan.waves
                for vm in wave.vms
                if self._store.vm_state(plan.plan_id, vm.vm_key) not in _VM_FINISHED
            )
            return self._finish(
                PlanState.PAUSED_WINDOW_END,
                Alert(AlertEvent.PLAN_HALTED, plan.customer_id, plan.plan_id, message=_WINDOW_ENDED_MESSAGE),
                event_kind="plan_paused_window_end",
                event_message=f"{_WINDOW_ENDED_MESSAGE}, {open_vms} VMs offen.",
            )
        return self._finish_done(plan)

    def _finish(
        self, state: PlanState, alert: Alert, event_kind: str | None = None, event_message: str | None = None
    ) -> PlanState:
        """Store the final plan state and its event, then alert, even if a store write fails (R42)."""
        with self._alerts.emit_after_writes(alert, self._log):
            self._store.set_plan_state(alert.plan_id, state)
            self._store.append_event(
                alert.plan_id,
                event_kind if event_kind is not None else f"plan_{state.value.lower()}",
                event_message if event_message is not None else alert.message,
            )
        return state

    def _finish_done(self, plan: MigrationPlan) -> PlanState:
        states = [
            self._store.vm_state(plan.plan_id, vm.vm_key) for wave in plan.waves for vm in wave.vms
        ]
        moved = sum(1 for s in states if s in _VM_FINISHED)
        rework = sum(1 for s in states if s == VmState.DONE_WITH_REWORK)
        message = f"Plan abgeschlossen: {moved} VMs umgezogen, davon {rework} mit Nacharbeit."
        alert = Alert(AlertEvent.PLAN_FINISHED, plan.customer_id, plan.plan_id, message=message)
        try:
            return self._finish(PlanState.DONE, alert)
        finally:
            # A finished plan needs no credentials any more. Cleared after the DONE event and the alert, which
            # still need the vault to redact; also cleared if the DONE write failed (HALTED/PAUSED keep theirs).
            self._vault.clear(plan.plan_id)

    def _halt_unexpected(self, plan_id: str, customer_id: str, exc: Exception) -> PlanState:
        # The last handler: if the HALTED write fails as well, the alert has gone out and run() returns HALTED.
        message = f"Interner Fehler der Engine: {self._vault.redact(_describe(exc))}"
        self._log.error("Plan %s: %s", plan_id, message)  # no exc_info: the traceback is not redacted
        return self._finish(PlanState.HALTED, Alert(AlertEvent.PLAN_HALTED, customer_id, plan_id, message=message))

    def _log_internal_error(self, plan_id: str, exc: Exception) -> None:
        try:
            self._log.error(
                "Plan %s: Interner Fehler der Engine, Plan gilt als angehalten: %s",
                plan_id, self._vault.redact(_describe(exc)),
            )  # no exc_info: the traceback is not redacted
        except Exception:  # noqa: BLE001 - logging must not raise either
            pass

    # -- wave level ------------------------------------------------------------

    def _run_wave(
        self, pool: ThreadPoolExecutor, plan: MigrationPlan, index: int, policy, progress: _Progress  # noqa: ANN001
    ) -> None:
        blocked = self._blocked_vm(plan, index)
        if blocked is not None:
            vm_key, vm_state = blocked
            message = f"VM {vm_key} steht auf {vm_state}; keine automatische Wiederholung, Freigabe durch einen Admin nötig."
            progress.failure = Alert(AlertEvent.PLAN_HALTED, plan.customer_id, plan.plan_id, vm_key, message=message)
            return
        in_flight: dict[Future[VmResult], VmEntry] = {}
        for vm in plan.waves[index].vms:
            if self._store.vm_state(plan.plan_id, vm.vm_key) in _VM_FINISHED:
                continue
            self._wait_for_slot(plan, in_flight, plan.max_parallel, progress)
            if progress.failure is not None:
                break
            # Checked right before each submission: the end of the window is never missed by a pre-queued VM.
            if self._window_closed(plan):
                progress.window_ended = True
                break
            in_flight[pool.submit(self._run_one, plan, vm, policy)] = vm
        while in_flight:
            self._wait_for_any(in_flight)
            self._reap(plan, in_flight, progress)

    def _blocked_vm(self, plan: MigrationPlan, index: int) -> tuple[str, VmState] | None:
        for wave in plan.waves[: index + 1]:
            for vm in wave.vms:
                vm_state = self._store.vm_state(plan.plan_id, vm.vm_key)
                if vm_state in _VM_NEEDS_HUMAN:
                    return vm.vm_key, vm_state
        return None

    def _window_closed(self, plan: MigrationPlan) -> bool:
        return plan.window is not None and not self._clock.now() < plan.window.end_utc()

    def _wait_for_slot(
        self, plan: MigrationPlan, in_flight: dict[Future[VmResult], VmEntry], limit: int, progress: _Progress
    ) -> None:
        while True:
            self._reap(plan, in_flight, progress)
            if len(in_flight) < limit:
                return
            self._wait_for_any(in_flight)

    @staticmethod
    def _wait_for_any(in_flight: dict[Future[VmResult], VmEntry]) -> None:
        wait(list(in_flight), return_when=FIRST_COMPLETED)

    def _reap(self, plan: MigrationPlan, in_flight: dict[Future[VmResult], VmEntry], progress: _Progress) -> None:
        for future in [f for f in in_flight if f.done()]:
            vm = in_flight.pop(future)
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - _run_one failed in its own error handling
                result = VmResult(VmState.NEEDS_ADMIN, None, _describe(exc))
            safe_message = self._vault.redact(result.message)  # VmResult.message is raw
            if result.state in _VM_NEEDS_HUMAN:
                self._log.warning("VM %s endete als %s: %s", vm.vm_key, result.state, safe_message)
                if progress.failure is None:
                    step = f" in Schritt {result.failed_step}" if result.failed_step else ""
                    message = f"VM {vm.vm_key} endete als {result.state}{step}: {safe_message}"
                    progress.failure = Alert(
                        AlertEvent.PLAN_HALTED, plan.customer_id, plan.plan_id, vm.vm_key, result.failed_step, message
                    )

    # -- VM level (runs in a pool thread) ----------------------------------------

    def _run_one(self, plan: MigrationPlan, vm: VmEntry, policy) -> VmResult:  # noqa: ANN001
        plan_id = plan.plan_id
        try:
            steps = self._step_factory(vm)
            ctx = StepContext(
                plan=plan,
                vm=vm,
                credential=lambda key: self._vault.get(plan_id, key),
                log=self._log.getChild(f"vm.{vm.vm_key}"),
                cancel=threading.Event(),
                shared={},
            )
            return run_vm(
                ctx, steps, self._store, self._rollback, policy, self._alerts, plan.customer_id,
                rollback_timeout_s=self._rollback_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 - nobody knows what state the VM is in: needs an admin
            message = self._vault.redact(_describe(exc))
            self._log.error("VM %s: unerwarteter Fehler: %s", vm.vm_key, message)  # no exc_info (not redacted)
            alert = Alert(AlertEvent.VM_FAILED, plan.customer_id, plan_id, vm.vm_key, None, message)
            with self._alerts.emit_after_writes(alert, self._log):
                self._store.set_vm_state(plan_id, vm.vm_key, VmState.NEEDS_ADMIN)
            return VmResult(VmState.NEEDS_ADMIN, None, message)


_RESTART_MESSAGES = {
    PlanState.RUNNING: "Worker neu gestartet: Plan wartet auf erneute Eingabe der Zugangsdaten.",
    PlanState.SCHEDULED: "Worker vor dem Startzeitpunkt neu gestartet: Plan wartet auf erneute Eingabe der Zugangsdaten.",
    # R45: already parked by an earlier restart; credentials entered since then (if any) are lost again.
    PlanState.WAITING_FOR_CREDENTIALS: (
        "Worker erneut neu gestartet: Zugangsdaten sind nicht mehr vorhanden (auch zwischenzeitlich eingegebene), "
        "Plan wartet weiter auf Eingabe."
    ),
}


def recover_after_restart(
    store: Store, alerts: AlertDispatcher, log: logging.Logger | None = None
) -> list[str]:
    """Park plans until the credentials are entered again (the RAM vault is empty after a restart).

    Parks every RUNNING plan, and every SCHEDULED plan that needs credentials (spec 7.7: restart before the start
    time). A plan already in WAITING_FOR_CREDENTIALS keeps its state but is alerted again (R45: credentials
    entered since an earlier restart are lost). Returns the plan_ids that now wait for credentials.
    Steps and VM states stay as they are; RUNNING steps are clarified by probe() when the plan resumes.
    Never rolls anything back (it has no RollbackActions). Never raises: each plan is handled on its own, and the
    alert never depends on a successful store write (R39, R42).
    """
    log = log if log is not None else logging.getLogger("pmworker.engine")
    recovered: list[str] = []
    try:
        plans = store.list_plans()
    except Exception as exc:  # noqa: BLE001 - must never raise
        _log_recover_failure(log, alerts, "Planliste", exc)
        return recovered
    for plan_id, state in plans:
        if state not in _RESTART_MESSAGES:
            continue
        try:
            _park_after_restart(store, alerts, log, plan_id, state, recovered)
        except Exception as exc:  # noqa: BLE001 - one bad plan must not stop the others
            _log_recover_failure(log, alerts, f"Plan {plan_id}", exc)
    return recovered


def _park_after_restart(
    store: Store, alerts: AlertDispatcher, log: logging.Logger, plan_id: str, state: PlanState, recovered: list[str]
) -> None:
    # Only a read: a plan that cannot be loaded is still parked and alerted, with an unknown customer.
    try:
        plan: MigrationPlan | None = store.load_plan(plan_id)
    except Exception as exc:  # noqa: BLE001
        _log_recover_failure(log, alerts, f"Plan {plan_id} laden", exc)
        plan = None
    # A SCHEDULED/WAITING plan that cannot be loaded may need credentials: parked (alerted) to be safe.
    if state != PlanState.RUNNING and plan is not None and not plan.required_credentials:
        return
    customer_id = plan.customer_id if plan is not None else _UNKNOWN_CUSTOMER
    message = _RESTART_MESSAGES[state]
    alert = Alert(AlertEvent.WAITING_FOR_CREDENTIALS, customer_id, plan_id, message=message)
    with alerts.emit_after_writes(alert, log):
        if state != PlanState.WAITING_FOR_CREDENTIALS:
            store.set_plan_state(plan_id, PlanState.WAITING_FOR_CREDENTIALS)
        recovered.append(plan_id)
        store.append_event(plan_id, "waiting_for_credentials", message)


def _log_recover_failure(log: logging.Logger, alerts: AlertDispatcher, what: str, exc: Exception) -> None:
    # No exc_info: the traceback is not redacted.
    try:
        log.error(
            "Wiederherstellung nach Neustart: %s fehlgeschlagen: %s: %s", what, type(exc).__name__, alerts.redact(str(exc))
        )
    except Exception:  # noqa: BLE001 - logging must not raise either
        pass
