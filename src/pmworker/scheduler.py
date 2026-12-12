"""Scheduler: decides when a scheduled plan is handed to the engine.

Rules (spec 7.7):
- A plan never starts before its window start and never later than ``start + start_grace`` (inclusive).
  A missed start becomes START_MISSED and is never run late.
- Missing credentials park the plan in WAITING_FOR_CREDENTIALS (one alert, on the transition only).
- A plan that was already started (worker restart) is resumed only inside its window.
- Only SCHEDULED and WAITING_FOR_CREDENTIALS are handled. Everything else (PAUSED_WINDOW_END, HALTED,
  START_MISSED, ...) is left to an admin.
- One bad plan never affects the others, and tick() never raises.
- A plan handed to the engine that is still SCHEDULED after ``start + start_grace`` becomes START_MISSED (the engine
  failed before its first state write).
- An alert never depends on a successful store write.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import timedelta

from pmcore.models import MigrationPlan, started_in_current_window
from pmcore.states import PlanState
from pmworker.alerts import Alert, AlertDispatcher, AlertEvent
from pmworker.clock import Clock
from pmworker.store import Store
from pmworker.vault import CredentialVault

_HANDLED_STATES = frozenset({PlanState.SCHEDULED, PlanState.WAITING_FOR_CREDENTIALS})


class Scheduler:
    def __init__(
        self,
        store: Store,
        vault: CredentialVault,
        alerts: AlertDispatcher,
        clock: Clock,
        start_plan: Callable[[str], None],
        start_grace: timedelta = timedelta(minutes=15),
        log: logging.Logger | None = None,
    ) -> None:
        self._store = store
        self._vault = vault
        self._alerts = alerts
        self._clock = clock
        self._start_plan = start_plan
        self._grace = start_grace
        self._log = log if log is not None else logging.getLogger("pmworker.scheduler")
        # plan_id -> stored state at hand-off. In memory only: a worker restart starts empty on purpose.
        # forget() runs in API threads while tick() runs in the scheduler thread: every access holds
        # _handed_off_lock, which is never held during store calls or start_plan.
        self._handed_off: dict[str, PlanState] = {}
        self._handed_off_lock = threading.Lock()

    def forget(self, plan_id: str) -> None:
        """Drop the hand-off memory of the plan (thread-safe): the next tick() judges it afresh.

        Called after an admin changed something the stored state does not show, e.g. entered credentials.
        """
        with self._handed_off_lock:
            self._handed_off.pop(plan_id, None)

    def tick(self) -> dict[str, PlanState]:
        """Check all plans once. Returns the plans whose stored state this call changed (hand-offs are not changes)."""
        changed: dict[str, PlanState] = {}
        try:
            plans = self._store.list_plans()
        except Exception as exc:  # noqa: BLE001 - tick must never raise
            self._log_failure("Planliste", exc)
            return changed
        for plan_id, state in plans:
            if state not in _HANDLED_STATES:
                with self._handed_off_lock:
                    self._handed_off.pop(plan_id, None)
                continue
            try:
                with self._handed_off_lock:
                    already_handed_off = self._handed_off.get(plan_id) == state
                if already_handed_off:
                    # Already handed to the engine, nothing has changed since. Still SCHEDULED: the engine failed
                    # before its first state write, so the start can still be missed (R43).
                    if state == PlanState.SCHEDULED:
                        self._miss_stale_hand_off(plan_id, state, changed)
                    continue
                self._handle(plan_id, state, changed)
            except Exception as exc:  # noqa: BLE001 - one bad plan must not stop the others
                self._log_failure(f"Plan {plan_id}", exc)
        return changed

    # -- per plan ------------------------------------------------------------------

    def _handle(self, plan_id: str, state: PlanState, changed: dict[str, PlanState]) -> None:
        plan = self._store.load_plan(plan_id)
        now = self._clock.now()
        missing = self._vault.missing(plan_id, plan.required_credentials)

        # Only WAITING_FOR_CREDENTIALS that was started in the current window is a resume (R35/R36). Every
        # other plan is a fresh start, even if a stale started_at is still set (Store.save_plan keeps it on a
        # reschedule).
        is_resume = state == PlanState.WAITING_FOR_CREDENTIALS and started_in_current_window(
            plan, self._store.started_at(plan_id)
        )
        if not is_resume:
            if plan.window is not None:
                start = plan.window.start_utc()
                if now < start:
                    return
                if now > start + self._grace:
                    self._start_missed(plan, state, changed)
                    return
            if missing:
                if state == PlanState.SCHEDULED:
                    self._wait_for_credentials(plan, state, missing, changed)
                return
        else:
            # Resume after a restart: the engine (or recover_after_restart) already alerted about missing credentials.
            if missing:
                return
            if plan.window is not None and now >= plan.window.end_utc():
                self._transition(
                    plan, state, PlanState.PAUSED_WINDOW_END, "plan_paused_window_end", AlertEvent.PLAN_HALTED,
                    "Wartungsfenster beendet, bevor der Plan fortgesetzt werden konnte – Plan pausiert",
                    changed,
                )
                return

        # Recorded before start_plan: a forget() from now on (e.g. credentials entered while the engine runs)
        # is not overwritten by a late record.
        with self._handed_off_lock:
            self._handed_off[plan_id] = state
        try:
            self._start_plan(plan_id)
        except Exception:
            # Not handed off: tried again on the next tick.
            with self._handed_off_lock:
                self._handed_off.pop(plan_id, None)
            raise

    def _miss_stale_hand_off(self, plan_id: str, state: PlanState, changed: dict[str, PlanState]) -> None:
        plan = self._store.load_plan(plan_id)
        if plan.window is None or not self._clock.now() > plan.window.start_utc() + self._grace:
            return
        # Dropped first: if the transition fails, the next tick treats the plan as not handed off and retries.
        with self._handed_off_lock:
            self._handed_off.pop(plan_id, None)
        self._start_missed(plan, state, changed)

    def _start_missed(self, plan: MigrationPlan, from_state: PlanState, changed: dict[str, PlanState]) -> None:
        self._transition(
            plan, from_state, PlanState.START_MISSED, "start_missed", AlertEvent.START_MISSED,
            f"Startzeit verpasst (Toleranz {self._grace_text()} überschritten)"
            " – Plan wird nicht verspätet gestartet",
            changed,
        )

    def _wait_for_credentials(
        self, plan: MigrationPlan, from_state: PlanState, missing: list[str], changed: dict[str, PlanState]
    ) -> None:
        self._transition(
            plan, from_state, PlanState.WAITING_FOR_CREDENTIALS, "waiting_for_credentials",
            AlertEvent.WAITING_FOR_CREDENTIALS,
            f"Zugangsdaten fehlen: {', '.join(missing)}. Plan wartet auf Eingabe.",
            changed,
        )

    def _transition(
        self,
        plan: MigrationPlan,
        from_state: PlanState,
        state: PlanState,
        kind: str,
        event: AlertEvent,
        message: str,
        changed: dict[str, PlanState],
    ) -> None:
        # R42: the alert goes out even if a store write fails; the error then reaches tick()'s per-plan handler.
        alert = Alert(event, plan.customer_id, plan.plan_id, message=message)
        with self._alerts.emit_after_writes(alert, self._log) as writes:
            # Compare-and-set: an admin may have changed the plan since list_plans(). Lost: no event, no alert.
            if not self._store.transition_plan(plan.plan_id, {from_state}, state):
                writes.skip()
                self._log.warning(
                    "Plan %s hat seinen Zustand inzwischen geändert, Übergang nach %s entfällt.", plan.plan_id, state
                )
                return
            changed[plan.plan_id] = state
            self._store.append_event(plan.plan_id, kind, message)

    def _grace_text(self) -> str:
        return f"{self._grace.total_seconds() / 60:g} min"

    def _log_failure(self, what: str, exc: Exception) -> None:
        # No exc_info: the traceback could carry unredacted text.
        try:
            detail = self._vault.redact(str(exc))
        except Exception:  # noqa: BLE001
            detail = "(Details unterdrückt)"
        try:
            self._log.error("Zeitplaner: %s übersprungen: %s: %s", what, type(exc).__name__, detail)
        except Exception:  # noqa: BLE001 - logging must not raise either
            pass
