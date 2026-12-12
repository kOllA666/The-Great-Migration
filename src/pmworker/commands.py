"""Admin commands on plans: the layer between the API and Store/Engine/Scheduler.

Every command is a compare-and-set state change and records one event naming the acting admin. Event and error
texts never contain credential values (keys are fine). The API maps ``CommandError.status`` to the HTTP status.

One lock serializes the commands that change a plan's state or its credentials (all of them, ``resume`` included):
``save_plan`` writes the state again after its transition, so a concurrent ``schedule``/``cancel`` must not slip
in between. The engine and the
scheduler do not take this lock; they only act on SCHEDULED/RUNNING plans, which these commands do not leave
half-changed.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime

from pmcore.models import MaintenanceWindow, MigrationPlan, validate_plan
from pmcore.states import PLAN_STATE_LABELS, PlanState, VmState
from pmworker.admins import AdminIdentity
from pmworker.clock import Clock
from pmworker.profile_store import ProfileStore
from pmworker.store import Store
from pmworker.vault import CredentialVault

EDITABLE = frozenset(
    {PlanState.DRAFT, PlanState.SCHEDULED, PlanState.WAITING_FOR_CREDENTIALS, PlanState.START_MISSED}
)
CANCELLABLE = frozenset(
    {
        PlanState.DRAFT,
        PlanState.SCHEDULED,
        PlanState.WAITING_FOR_CREDENTIALS,
        PlanState.HALTED,
        PlanState.PAUSED_WINDOW_END,
        PlanState.START_MISSED,
    }
)
RESUMABLE = frozenset({PlanState.HALTED, PlanState.PAUSED_WINDOW_END})
# START_MISSED too: a rescheduled plan that misses its new start keeps started_at, so save_plan refuses it.
RESCHEDULABLE = RESUMABLE | {PlanState.START_MISSED}

_SCHEDULABLE = frozenset({PlanState.DRAFT, PlanState.START_MISSED})
_CREDENTIALS_CLOSED = frozenset({PlanState.DONE, PlanState.CANCELLED})
_NEEDS_ADMIN = frozenset({VmState.FAILED, VmState.NEEDS_ADMIN})


def _window_timing_errors(window: MaintenanceWindow, now: datetime) -> list[str]:
    """Problems of a new window relative to now (German texts; empty list = usable).

    Only called for a window that validate_plan accepted, so start_utc()/end_utc() work and end > start.
    The scheduler starts a plan at the earliest at window start and marks it START_MISSED after start + 15 min.
    """
    # Start exactly at now is fine: the scheduler starts at now >= start. A start in the past is refused even when
    # it lies within the scheduler's grace: "start now" means a start time a minute ahead, never a late one.
    if window.end_utc() <= now:
        return ["Das Wartungsfenster ist schon vorbei."]
    if window.start_utc() < now:
        return ["Der Start des Wartungsfensters liegt in der Vergangenheit."]
    return []


class CommandError(Exception):
    status = 500


class NotFound(CommandError):
    status = 404


class Conflict(CommandError):
    status = 409


class Invalid(CommandError):
    status = 422

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class PlanCommands:
    def __init__(
        self,
        store: Store,
        vault: CredentialVault,
        profiles: ProfileStore,
        forget: Callable[[str], None],
        start_plan: Callable[[str], None],
        log: logging.Logger,
        steps_available: bool,
        clock: Clock,
    ) -> None:
        self._store = store
        self._vault = vault
        self._profiles = profiles
        self._forget = forget
        self._start_plan = start_plan
        self._log = log
        self._steps_available = steps_available
        self._clock = clock
        self._lock = threading.Lock()

    # -- helpers -------------------------------------------------------------

    def _state(self, plan_id: str) -> PlanState:
        try:
            return self._store.plan_state(plan_id)
        except KeyError:
            raise NotFound(f"Unbekannter Plan: {plan_id}") from None

    def _lost(self, plan_id: str) -> Conflict:
        """The Conflict for a lost compare-and-set, with the state read afresh."""
        return Conflict(f"Plan hat inzwischen den Zustand {PLAN_STATE_LABELS[self._state(plan_id)]}.")

    def _event(self, plan_id: str, kind: str, message: str, actor: AdminIdentity) -> None:
        self._store.append_event(plan_id, kind, message, actor=actor.name)
        self._log.info("Plan %s: %s", plan_id, message)

    # -- commands ------------------------------------------------------------

    def save_plan(self, plan: MigrationPlan, actor: AdminIdentity) -> PlanState:
        errors = validate_plan(plan)
        profile = self._profiles.load()
        if profile is not None and plan.customer_id != profile.customer_id:
            errors.append(
                f"Der Plan gehört zu Kunde {plan.customer_id}, das gespeicherte Profil zu Kunde {profile.customer_id}."
            )
        if errors:
            raise Invalid(errors)
        with self._lock:
            try:
                state: PlanState | None = self._store.plan_state(plan.plan_id)
            except KeyError:
                state = None
            if state is None:
                self._store.save_plan(plan, PlanState.DRAFT)
            else:
                if self._store.started_at(plan.plan_id) is not None:
                    raise Conflict("Plan wurde schon gestartet und kann nicht mehr geändert werden.")
                if state not in EDITABLE:
                    raise Conflict(
                        f"Plan hat den Zustand {PLAN_STATE_LABELS[state]} und kann nicht mehr geändert werden."
                    )
                if not self._store.transition_plan(plan.plan_id, EDITABLE, PlanState.DRAFT):
                    raise self._lost(plan.plan_id)
                self._store.save_plan(plan, PlanState.DRAFT)
            self._forget(plan.plan_id)
            self._event(plan.plan_id, "plan_saved", f"Plan gespeichert von {actor.name}.", actor)
        return PlanState.DRAFT

    def schedule(self, plan_id: str, actor: AdminIdentity) -> PlanState:
        with self._lock:
            state = self._state(plan_id)
            if not self._steps_available:
                raise Conflict("Diese Worker-Version enthält noch keine Migrationsschritte (folgen mit Plan 4).")
            plan = self._store.load_plan(plan_id)
            profile = self._profiles.load()
            if profile is None or profile.customer_id != plan.customer_id:
                raise Conflict(f"Kundenprofil passt nicht zum Plan – Profil für {plan.customer_id} speichern.")
            if state not in _SCHEDULABLE:
                raise self._lost(plan_id)
            # A started plan (a rescheduled one that missed its new start) goes through reschedule: wiping
            # started_at here would make the half-migrated plan editable again.
            if self._store.started_at(plan_id) is not None:
                raise Conflict("Plan wurde schon gestartet – neues Wartungsfenster über „Neu einplanen“ setzen.")
            if not self._store.transition_plan(plan_id, _SCHEDULABLE, PlanState.SCHEDULED):
                raise self._lost(plan_id)
            self._forget(plan_id)
            self._event(
                plan_id,
                "plan_scheduled",
                f"Plan eingeplant von {actor.name}: Eingriffe an der Quellseite genehmigt. "
                f"(Fehlerverhalten: {profile.failure_policy.value})",
                actor,
            )
        return PlanState.SCHEDULED

    def enter_credentials(self, plan_id: str, values: Mapping[str, str], actor: AdminIdentity) -> list[str]:
        """Store the values in the vault; returns the stored keys (sorted). Nothing is stored if any value is bad."""
        with self._lock:
            state = self._state(plan_id)
            if state in _CREDENTIALS_CLOSED:
                raise Conflict(
                    f"Plan hat den Zustand {PLAN_STATE_LABELS[state]}; Zugangsdaten werden nicht mehr gebraucht."
                )
            required = set(self._store.load_plan(plan_id).required_credentials)
            errors = [] if values else ["Es wurden keine Zugangsdaten übergeben."]
            unknown = 0
            for key, value in values.items():
                if key not in required:
                    unknown += 1  # never echoed: a client that swapped key and value would send the secret back
                elif not isinstance(value, str) or not value:
                    errors.append(f"Der Wert für {key} fehlt oder ist leer.")
            if unknown:
                errors.append(f"Unbekannte Zugangsdaten-Schlüssel: {unknown} Stück.")
            if errors:
                raise Invalid(errors)
            for key, value in values.items():
                self._vault.put(plan_id, key, value, entered_by=actor.name)
            self._forget(plan_id)
            keys = sorted(values)
            self._event(
                plan_id, "credentials_entered", f"Zugangsdaten eingegeben von {actor.name}: {', '.join(keys)}.", actor
            )
        return keys

    def resume(self, plan_id: str, actor: AdminIdentity) -> PlanState:
        with self._lock:
            state = self._state(plan_id)
            if state not in RESUMABLE:
                raise Conflict(
                    f"Plan hat den Zustand {PLAN_STATE_LABELS[state]} und kann nicht fortgesetzt werden."
                )
            window = self._store.load_plan(plan_id).window
            if window is not None and window.end_utc() <= self._clock.now():
                raise Conflict("Wartungsfenster ist vorbei – Plan kann nicht fortgesetzt werden.")
            stuck = sorted(key for key, vm in self._store.vm_states(plan_id).items() if vm in _NEEDS_ADMIN)
            if stuck:
                raise Conflict(
                    f"VMs im Zustand FAILED oder NEEDS_ADMIN müssen erst zurückgesetzt werden: {', '.join(stuck)}."
                )
            self._event(plan_id, "plan_resume_requested", f"Fortsetzen angefordert von {actor.name}.", actor)
            self._start_plan(plan_id)
            return self._state(plan_id)

    def reschedule(self, plan_id: str, window: MaintenanceWindow, actor: AdminIdentity) -> PlanState:
        """Give a halted, paused or missed plan a new window and schedule it again.

        Only the window changes. started_at and the VM states stay: finished VMs are not migrated again, and the
        plan still counts as started (save_plan keeps refusing edits). Like ``schedule``, this approves the
        source-side actions for the new window.
        """
        with self._lock:
            state = self._state(plan_id)
            if not self._steps_available:
                raise Conflict("Diese Worker-Version enthält noch keine Migrationsschritte (folgen mit Plan 4).")
            plan = self._store.load_plan(plan_id)
            profile = self._profiles.load()
            if profile is None or profile.customer_id != plan.customer_id:
                raise Conflict(f"Kundenprofil passt nicht zum Plan – Profil für {plan.customer_id} speichern.")
            if state not in RESCHEDULABLE:
                raise Conflict(
                    f"Plan hat den Zustand {PLAN_STATE_LABELS[state]} und kann nicht neu eingeplant werden."
                )
            moved = replace(plan, window=window)
            try:
                errors = validate_plan(moved)
            except (OSError, OverflowError) as exc:
                # A time zone name the OS rejects (too long) or a date outside the UTC range (as in _parse_plan).
                raise Invalid([f"Wartungsfenster nicht auswertbar ({type(exc).__name__})."]) from None
            if not errors:  # the timing check needs a window that converts to UTC
                errors = _window_timing_errors(window, self._clock.now())
            if errors:
                raise Invalid(errors)
            stuck = sorted(key for key, vm in self._store.vm_states(plan_id).items() if vm in _NEEDS_ADMIN)
            if stuck:
                raise Conflict(
                    f"VMs im Zustand FAILED oder NEEDS_ADMIN müssen erst zurückgesetzt werden: {', '.join(stuck)}."
                )
            if not self._store.replace_plan_if(moved, RESCHEDULABLE, PlanState.SCHEDULED):
                raise self._lost(plan_id)
            self._forget(plan_id)
            self._event(
                plan_id,
                "plan_rescheduled",
                f"Plan neu eingeplant von {actor.name} für {window.start_local.isoformat()} bis "
                f"{window.end_local.isoformat()} ({window.tz}): Eingriffe an der Quellseite genehmigt. "
                f"(Fehlerverhalten: {profile.failure_policy.value})",
                actor,
            )
        return PlanState.SCHEDULED

    def reset_vm(self, plan_id: str, vm_key: str, actor: AdminIdentity) -> None:
        with self._lock:
            state = self._state(plan_id)
            if state == PlanState.RUNNING:
                raise Conflict("Bei einem laufenden Plan kann keine VM zurückgesetzt werden.")
            plan = self._store.load_plan(plan_id)
            if not any(vm.vm_key == vm_key for wave in plan.waves for vm in wave.vms):
                raise NotFound(f"Unbekannte VM: {vm_key}")
            vm_state = self._store.vm_state(plan_id, vm_key)
            if vm_state not in _NEEDS_ADMIN:
                raise Conflict(
                    f"VM {vm_key} hat den Zustand {vm_state}; nur FAILED oder NEEDS_ADMIN lässt sich zurücksetzen."
                )
            self._store.reset_vm(plan_id, vm_key)
            self._event(
                plan_id,
                "vm_reset",
                f"VM {vm_key} zurückgesetzt von {actor.name}: beginnt beim Fortsetzen von vorn. "
                "Reste früherer Versuche auf der Proxmox-Seite vorher prüfen.",
                actor,
            )

    def cancel(self, plan_id: str, actor: AdminIdentity) -> PlanState:
        with self._lock:
            self._state(plan_id)  # NotFound for an unknown plan
            if not self._store.transition_plan(plan_id, CANCELLABLE, PlanState.CANCELLED):
                if self._state(plan_id) == PlanState.RUNNING:
                    raise Conflict("Ein laufender Plan kann in dieser Version nicht abgebrochen werden.")
                raise self._lost(plan_id)
            self._vault.clear(plan_id)
            self._forget(plan_id)
            self._event(plan_id, "plan_cancelled", f"Plan abgebrochen von {actor.name}.", actor)
        return PlanState.CANCELLED
