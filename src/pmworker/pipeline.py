"""Per-VM pipeline: runs the steps in order, resumes after a crash, enforces timeouts, rolls back."""
from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from typing import TypeVar

from pmcore.models import FailurePolicy
from pmcore.states import StepName, StepStatus, VmState
from pmworker.alerts import Alert, AlertDispatcher, AlertEvent
from pmworker.steps.base import ProbeResult, RollbackActions, Step, StepContext
from pmworker.store import Store


@dataclass(frozen=True)
class VmResult:
    state: VmState
    failed_step: StepName | None = None
    # Failure text as produced by the step. Not redacted here: store and alert dispatcher redact
    # their own copies, so callers must redact before logging or displaying this field.
    message: str = ""


class _StepTimedOut(Exception):
    def __init__(self, thread_alive: bool) -> None:
        super().__init__()
        # True if the call was still running after the bounded post-wait (R37).
        self.thread_alive = thread_alive


_T = TypeVar("_T")

# Bounded wait for an abandoned thread after a timeout (R37): min(max(timeout * 0.1, 0.05), 30) seconds.
_GRACE_FACTOR = 0.1
_GRACE_MIN_S = 0.05
_GRACE_MAX_S = 30.0

_UNRESPONSIVE = "Schritt-Thread reagiert nicht"
_SOURCE_NOT_STARTED = "Quelle wurde nicht gestartet"


def _grace_s(timeout_s: float) -> float:
    return min(max(timeout_s * _GRACE_FACTOR, _GRACE_MIN_S), _GRACE_MAX_S)


def _call_with_timeout(name: str, timeout_s: float, ctx: StepContext, func: Callable[[StepContext], _T]) -> _T:
    """Call func(ctx) (step.run, step.probe or a rollback action) in its own thread, limited by timeout_s.

    On timeout set ctx.cancel, wait up to _grace_s(timeout_s) for the thread to end, then abandon it and raise
    _StepTimedOut, which tells whether the thread is still running.
    """
    # Deliberately no `with` block: leaving it would wait for a hung thread.
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
    try:
        future = executor.submit(func, ctx)
        done, _ = wait([future], timeout=timeout_s)
        if not done:
            ctx.cancel.set()
            done, _ = wait([future], timeout=_grace_s(timeout_s))
            raise _StepTimedOut(thread_alive=not done)
        return future.result()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def run_vm(
    ctx: StepContext,
    steps: Sequence[Step],
    store: Store,
    rollback: RollbackActions,
    policy: FailurePolicy,
    alerts: AlertDispatcher,
    customer_id: str,
    *,
    rollback_timeout_s: float = 300.0,
) -> VmResult:
    plan_id = ctx.plan.plan_id
    vm_key = ctx.vm.vm_key

    def alert_after_writes(event: AlertEvent, step: StepName, message: str = ""):  # noqa: ANN202
        # R42: the store writes of the with-block never decide whether the alert goes out.
        return alerts.emit_after_writes(Alert(event, customer_id, plan_id, vm_key, step, message), ctx.log)

    def needs_admin_after_probe(step: StepName, message: str, event_kind: str = "probe_unknown") -> VmResult:
        # The step status stays as stored (RUNNING/TIMED_OUT) so the admin sees where it stopped; no rollback, because
        # nobody knows whether the step's effect has occurred.
        ctx.log.error("VM %s: %s", vm_key, message)
        with alert_after_writes(AlertEvent.VM_FAILED, step, message):
            store.set_vm_state(plan_id, vm_key, VmState.NEEDS_ADMIN)
            store.append_event(plan_id, event_kind, message)
        return VmResult(VmState.NEEDS_ADMIN, step, message)

    def fail(step: StepName, status: StepStatus, message: str, thread_alive: bool = False) -> VmResult:
        ctx.log.error("VM %s: Schritt %s: %s", vm_key, step, message)
        # Decided on the store status at the time of failure: if SHUTDOWN_SOURCE itself failed or timed out, its
        # status is RUNNING (set before the run), not DONE, so the source VM is left alone.
        must_roll_back = (
            policy == FailurePolicy.RESTART_SOURCE_AND_HALT
            and store.step_status(plan_id, vm_key, StepName.SHUTDOWN_SOURCE) == StepStatus.DONE
        )
        if status == StepStatus.TIMED_OUT:
            with alert_after_writes(AlertEvent.STEP_TIMEOUT, step, message):
                store.set_step(plan_id, vm_key, step, status, detail=message)

        def persist(vm_state: VmState, event_kind: str | None = None, event_text: str = "") -> None:
            if status != StepStatus.TIMED_OUT:  # TIMED_OUT was written above, before STEP_TIMEOUT
                store.set_step(plan_id, vm_key, step, status, detail=message)
            store.set_vm_state(plan_id, vm_key, vm_state)
            if event_kind is not None:
                store.append_event(plan_id, event_kind, event_text)

        if thread_alive:
            # R37: the abandoned thread may still act on the VM. No rollback, an admin decides.
            hint = f"{_UNRESPONSIVE} – {_SOURCE_NOT_STARTED}" if must_roll_back else _UNRESPONSIVE
            full = f"{message} {hint}."
            ctx.log.error("VM %s: %s", vm_key, hint)
            with alert_after_writes(AlertEvent.VM_FAILED, step, full):
                persist(VmState.NEEDS_ADMIN, "step_thread_unresponsive", full)
            return VmResult(VmState.NEEDS_ADMIN, step, full)
        if not must_roll_back:
            with alert_after_writes(AlertEvent.VM_FAILED, step, message):
                persist(VmState.FAILED)
            return VmResult(VmState.FAILED, step, message)
        # R38: VM_FAILED goes out before the rollback, so a hanging rollback cannot swallow it. NEEDS_ADMIN is
        # persisted before touching the source VM: if the worker dies mid-rollback, the stored state must say
        # NEEDS_ADMIN (never FAILED) so nothing is restarted automatically (spec 7.4).
        with alert_after_writes(AlertEvent.VM_FAILED, step, f"{message} Rücksetzen läuft."):
            persist(VmState.NEEDS_ADMIN)
        return roll_back(step, message)

    def roll_back(step: StepName, message: str) -> VmResult:
        actions = (
            ("stop_and_detach_new", rollback.stop_and_detach_new),
            ("start_source", rollback.start_source),
        )
        for action_name, action in actions:
            # Spec 7.4 order: start_source is only reached if stop_and_detach_new returned. Each action gets its
            # own fresh cancel: ctx.cancel may already be set (timeout, abort) and a rollback that honors cancel
            # must not be aborted by it (R18).
            action_ctx = replace(ctx, cancel=threading.Event())
            try:
                _call_with_timeout(f"rollback-{action_name}", rollback_timeout_s, action_ctx, action)
            except _StepTimedOut:
                problem = f"Rücksetzen hängt: {action_name} ohne Ergebnis nach {rollback_timeout_s:g} s."
                return rollback_failed(step, message, problem)
            except Exception as exc:  # noqa: BLE001 - any rollback error needs an admin
                return rollback_failed(step, message, f"Rücksetzen fehlgeschlagen: {_describe(exc)}")
        note = f"Quell-VM {vm_key} nach Fehlschlag in Schritt {step} neu gestartet."
        with alert_after_writes(AlertEvent.SOURCE_RESTARTED, step, note):
            store.append_event(plan_id, "source_restarted", note)
            store.set_vm_state(plan_id, vm_key, VmState.FAILED)
        return VmResult(VmState.FAILED, step, message)

    def rollback_failed(step: StepName, message: str, problem: str) -> VmResult:
        full = f"{message} {problem}"
        ctx.log.error("VM %s: %s", vm_key, problem)
        with alert_after_writes(AlertEvent.VM_FAILED, step, full):
            store.set_vm_state(plan_id, vm_key, VmState.NEEDS_ADMIN)
            store.append_event(plan_id, "rollback_failed", full)
        return VmResult(VmState.NEEDS_ADMIN, step, full)

    store.set_vm_state(plan_id, vm_key, VmState.RUNNING)
    rework = False
    for step in steps:
        record = store.step_record(plan_id, vm_key, step.name)
        status = record.status
        if status == StepStatus.DONE:
            # Resume: rework flag and step data come from the store, in path order (R41).
            rework = rework or record.needs_rework
            ctx.shared.update(record.data)
            continue
        # RUNNING: left running by a crash. TIMED_OUT: the abandoned thread may have finished
        # the work. Either way ask the step what happened. FAILED and PENDING just run again.
        if status in (StepStatus.RUNNING, StepStatus.TIMED_OUT):
            try:
                probe = _call_with_timeout(f"probe-{step.name}", step.timeout_s, ctx, step.probe)
            except _StepTimedOut as timed_out:
                message = (
                    f"Prüfung von Schritt {step.name} nach Neustart: "
                    f"Zeitüberschreitung nach {step.timeout_s:g} s."
                )
                if timed_out.thread_alive:
                    return needs_admin_after_probe(
                        step.name, f"{message} {_UNRESPONSIVE}.", "step_thread_unresponsive"
                    )
                return needs_admin_after_probe(step.name, message)
            except Exception as exc:  # noqa: BLE001 - a raising probe is UNKNOWN
                return needs_admin_after_probe(
                    step.name,
                    f"Prüfung von Schritt {step.name} nach Neustart fehlgeschlagen: {_describe(exc)}",
                )
            if probe == ProbeResult.UNKNOWN:
                return needs_admin_after_probe(
                    step.name,
                    f"Zustand von Schritt {step.name} nach Neustart unklar, manuelle Prüfung nötig.",
                )
            if probe == ProbeResult.DONE:
                # The stored record counts; without one there is no rework and no data.
                store.set_step(plan_id, vm_key, step.name, StepStatus.DONE)
                rework = rework or record.needs_rework
                ctx.shared.update(record.data)
                continue
        if ctx.cancel.is_set():
            return fail(step.name, StepStatus.FAILED, "abgebrochen")
        store.set_step(plan_id, vm_key, step.name, StepStatus.RUNNING)
        try:
            outcome = _call_with_timeout(f"step-{step.name}", step.timeout_s, ctx, step.run)
        except _StepTimedOut as timed_out:
            return fail(
                step.name,
                StepStatus.TIMED_OUT,
                f"Zeitüberschreitung nach {step.timeout_s:g} s.",
                thread_alive=timed_out.thread_alive,
            )
        except Exception as exc:  # noqa: BLE001 - a raising step is a failed step
            return fail(step.name, StepStatus.FAILED, _describe(exc))
        if not outcome.ok:
            return fail(step.name, StepStatus.FAILED, outcome.message or "Schritt fehlgeschlagen.")
        store.set_step(
            plan_id, vm_key, step.name, StepStatus.DONE,
            detail=outcome.message, needs_rework=outcome.needs_rework, data=outcome.data,
        )
        rework = rework or outcome.needs_rework
        # The same merge as on resume, so a resumed VM sees the same ctx.shared as an uninterrupted one.
        ctx.shared.update(outcome.data)
    store.set_vm_state(plan_id, vm_key, VmState.DONE_WITH_REWORK if rework else VmState.DONE)
    return VmResult(VmState.DONE_WITH_REWORK if rework else VmState.DONE)
