import logging
import threading
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fakes import FakeClock, make_plan, make_profile

from pmcore.models import FailurePolicy
from pmcore.states import PLAN_STATE_LABELS, PlanState, VmState
from pmworker.admins import AdminIdentity
from pmworker.commands import (
    CANCELLABLE,
    EDITABLE,
    RESCHEDULABLE,
    RESUMABLE,
    CommandError,
    Conflict,
    Invalid,
    NotFound,
    PlanCommands,
)
from pmworker.profile_store import ProfileDamaged, ProfileStore
from pmworker.store import Store
from pmworker.vault import CredentialVault

MAE = AdminIdentity("adm-1", "Mae")
KIM = AdminIdentity("adm-2", "Kim")
SECRET = "S3cr3t-X"


@pytest.fixture
def vault():
    return CredentialVault()


@pytest.fixture
def clock():
    return FakeClock(datetime(2027, 1, 1, tzinfo=UTC))


@pytest.fixture
def store(tmp_path, vault, clock):
    s = Store(tmp_path / "state.sqlite", redact=vault.redact, clock=clock)
    yield s
    s.close()


@pytest.fixture
def profiles(tmp_path):
    p = ProfileStore(tmp_path / "profile.json")
    p.save(make_profile())
    return p


@pytest.fixture
def forgotten():
    return []


@pytest.fixture
def started():
    return []


@pytest.fixture
def make_cmds(store, vault, profiles, forgotten, started, clock):
    def make(steps_available=True):
        return PlanCommands(
            store, vault, profiles, forgotten.append, started.append, logging.getLogger("test.commands"),
            steps_available, clock,
        )
    return make


@pytest.fixture
def cmds(make_cmds):
    return make_cmds()


def put(store, state, plan=None):
    store.save_plan(plan or make_plan(), state)


def events(store):
    return [(e.kind, e.message, e.actor) for e in store.events("plan-1")]


# -- constants and errors --------------------------------------------------------------------------------------

def test_constants():
    S = PlanState
    assert EDITABLE == {S.DRAFT, S.SCHEDULED, S.WAITING_FOR_CREDENTIALS, S.START_MISSED}
    assert CANCELLABLE == {S.DRAFT, S.SCHEDULED, S.WAITING_FOR_CREDENTIALS, S.HALTED, S.PAUSED_WINDOW_END, S.START_MISSED}
    assert RESUMABLE == {S.HALTED, S.PAUSED_WINDOW_END}

def test_error_status_codes():
    assert (NotFound("x").status, Conflict("x").status, Invalid(["a", "b"]).status) == (404, 409, 422)
    assert Invalid(["a", "b"]).errors == ["a", "b"] and isinstance(Invalid(["a"]), CommandError)
    assert str(NotFound("Unbekannter Plan: p")) == "Unbekannter Plan: p"


# -- save_plan ---------------------------------------------------------------------------------------------------

def test_save_new_plan_stores_draft_event_and_forgets(cmds, store, forgotten):
    assert cmds.save_plan(make_plan(), MAE) == PlanState.DRAFT
    assert store.plan_state("plan-1") == PlanState.DRAFT and store.load_plan("plan-1") == make_plan()
    assert events(store) == [("plan_saved", "Plan gespeichert von Mae.", "Mae")]
    assert forgotten == ["plan-1"]

@pytest.mark.parametrize("state", sorted(EDITABLE))
def test_save_editable_plan_returns_to_draft(cmds, store, state):
    put(store, state)
    edited = replace(make_plan(), max_parallel=3)
    assert cmds.save_plan(edited, KIM) == PlanState.DRAFT
    assert store.plan_state("plan-1") == PlanState.DRAFT and store.load_plan("plan-1").max_parallel == 3
    assert events(store) == [("plan_saved", "Plan gespeichert von Kim.", "Kim")]

@pytest.mark.parametrize("state", sorted(set(PlanState) - EDITABLE))
def test_save_rejected_when_state_not_editable(cmds, store, forgotten, state):
    put(store, state)
    with pytest.raises(Conflict):
        cmds.save_plan(replace(make_plan(), max_parallel=3), MAE)
    assert store.plan_state("plan-1") == state and store.load_plan("plan-1").max_parallel == 2
    assert events(store) == [] and forgotten == []

def test_save_started_plan_is_rejected_with_started_text(cmds, store):
    put(store, PlanState.RUNNING); store.mark_started("plan-1", datetime(2027, 1, 1, tzinfo=UTC))
    with pytest.raises(Conflict, match="Plan wurde schon gestartet und kann nicht mehr geändert werden."):
        cmds.save_plan(make_plan(), MAE)

def test_save_editable_but_started_is_rejected(cmds, store):
    put(store, PlanState.START_MISSED); store.mark_started("plan-1", datetime(2027, 1, 1, tzinfo=UTC))
    with pytest.raises(Conflict, match="schon gestartet"):
        cmds.save_plan(replace(make_plan(), max_parallel=3), MAE)
    assert store.plan_state("plan-1") == PlanState.START_MISSED and events(store) == []

def test_save_invalid_plan_raises_invalid_with_errors_and_stores_nothing(cmds, store, forgotten):
    with pytest.raises(Invalid) as e:
        cmds.save_plan(make_plan(duplicate_vm=True), MAE)
    assert e.value.errors and all(isinstance(x, str) for x in e.value.errors)
    assert store.list_plans() == [] and forgotten == []

def test_save_invalid_edit_leaves_existing_plan_untouched(cmds, store):
    put(store, PlanState.SCHEDULED)
    with pytest.raises(Invalid):
        cmds.save_plan(replace(make_plan(), max_parallel=0), MAE)
    assert store.plan_state("plan-1") == PlanState.SCHEDULED and store.load_plan("plan-1").max_parallel == 2

def test_save_plan_of_other_customer_than_profile_is_invalid(cmds, store):
    with pytest.raises(Invalid) as e:
        cmds.save_plan(replace(make_plan(), customer_id="kunde-2"), MAE)
    assert any("kunde-2" in x and "kunde-1" in x for x in e.value.errors) and store.list_plans() == []

def test_save_plan_without_profile_accepts_any_customer(tmp_path, store, vault, forgotten, started, clock):
    empty = ProfileStore(tmp_path / "none.json")
    c = PlanCommands(store, vault, empty, forgotten.append, started.append, logging.getLogger("t"), True, clock)
    assert c.save_plan(replace(make_plan(), customer_id="kunde-2"), MAE) == PlanState.DRAFT


# -- schedule ----------------------------------------------------------------------------------------------------

def test_schedule_draft(cmds, store, forgotten):
    put(store, PlanState.DRAFT)
    assert cmds.schedule("plan-1", MAE) == PlanState.SCHEDULED
    assert store.plan_state("plan-1") == PlanState.SCHEDULED
    assert events(store) == [
        ("plan_scheduled",
         "Plan eingeplant von Mae: Eingriffe an der Quellseite genehmigt. (Fehlerverhalten: halt_and_wait)", "Mae")
    ]
    assert forgotten == ["plan-1"]

def test_schedule_start_missed(cmds, store):
    put(store, PlanState.START_MISSED)
    assert cmds.schedule("plan-1", MAE) == PlanState.SCHEDULED

@pytest.mark.parametrize("state", sorted(set(PlanState) - {PlanState.DRAFT, PlanState.START_MISSED}))
def test_schedule_rejected_in_other_states(cmds, store, forgotten, state):
    put(store, state)
    with pytest.raises(Conflict):
        cmds.schedule("plan-1", MAE)
    assert store.plan_state("plan-1") == state and events(store) == [] and forgotten == []

def test_schedule_unknown_plan_is_not_found(cmds):
    with pytest.raises(NotFound, match="Unbekannter Plan: nope"):
        cmds.schedule("nope", MAE)

def test_schedule_without_steps_is_rejected(make_cmds, store):
    put(store, PlanState.DRAFT)
    with pytest.raises(Conflict, match=r"noch keine Migrationsschritte \(folgen mit Plan 4\)"):
        make_cmds(steps_available=False).schedule("plan-1", MAE)
    assert store.plan_state("plan-1") == PlanState.DRAFT and events(store) == []

def test_schedule_without_profile_is_rejected(tmp_path, store, vault, forgotten, started, clock):
    put(store, PlanState.DRAFT)
    c = PlanCommands(store, vault, ProfileStore(tmp_path / "none.json"), forgotten.append, started.append,
                     logging.getLogger("t"), True, clock)
    with pytest.raises(Conflict, match="Kundenprofil"):
        c.schedule("plan-1", MAE)
    assert store.plan_state("plan-1") == PlanState.DRAFT and events(store) == []

def test_schedule_with_profile_of_other_customer_is_rejected(tmp_path, store, vault, forgotten, started, clock):
    put(store, PlanState.DRAFT)
    profiles = ProfileStore(tmp_path / "other.json")
    profiles.save(replace(make_profile(), customer_id="kunde-2"))
    c = PlanCommands(store, vault, profiles, forgotten.append, started.append, logging.getLogger("t"), True, clock)
    with pytest.raises(Conflict) as e:
        c.schedule("plan-1", MAE)
    assert str(e.value) == "Kundenprofil passt nicht zum Plan – Profil für kunde-1 speichern."
    assert store.plan_state("plan-1") == PlanState.DRAFT and events(store) == [] and forgotten == []

def test_schedule_without_profile_uses_the_mismatch_text(tmp_path, store, vault, forgotten, started, clock):
    put(store, PlanState.DRAFT)
    c = PlanCommands(store, vault, ProfileStore(tmp_path / "none.json"), forgotten.append, started.append,
                     logging.getLogger("t"), True, clock)
    with pytest.raises(Conflict, match="Kundenprofil passt nicht zum Plan – Profil für kunde-1 speichern."):
        c.schedule("plan-1", MAE)

def test_schedule_event_names_the_failure_policy_of_the_profile(tmp_path, store, vault, forgotten, started, clock):
    put(store, PlanState.DRAFT)
    profiles = ProfileStore(tmp_path / "p.json")
    profiles.save(make_profile(FailurePolicy.RESTART_SOURCE_AND_HALT))
    c = PlanCommands(store, vault, profiles, forgotten.append, started.append, logging.getLogger("t"), True, clock)
    c.schedule("plan-1", MAE)
    assert events(store)[0][1].endswith(f" (Fehlerverhalten: {FailurePolicy.RESTART_SOURCE_AND_HALT.value})")

def test_schedule_and_save_with_damaged_profile_raise_profile_damaged(tmp_path, store, vault, forgotten, started, clock):
    put(store, PlanState.DRAFT)
    path = tmp_path / "broken.json"
    path.write_text("{kaputt", encoding="utf-8")
    c = PlanCommands(store, vault, ProfileStore(path), forgotten.append, started.append, logging.getLogger("t"), True, clock)
    with pytest.raises(ProfileDamaged, match="Kundenprofil beschädigt – bitte neu speichern."):
        c.schedule("plan-1", MAE)
    with pytest.raises(ProfileDamaged):
        c.save_plan(make_plan(), MAE)
    assert store.plan_state("plan-1") == PlanState.DRAFT and events(store) == [] and forgotten == []

def test_schedule_of_started_plan_is_rejected_and_points_to_reschedule(cmds, store, forgotten):
    # A rescheduled plan that missed its new start is START_MISSED with started_at set. Scheduling it would wipe
    # started_at and make the half-migrated plan editable again; reschedule keeps it.
    put(store, PlanState.START_MISSED); store.mark_started("plan-1", datetime(2026, 12, 1, tzinfo=UTC))
    with pytest.raises(Conflict) as e:
        cmds.schedule("plan-1", MAE)
    assert str(e.value) == "Plan wurde schon gestartet – neues Wartungsfenster über „Neu einplanen“ setzen."
    assert store.started_at("plan-1") == datetime(2026, 12, 1, tzinfo=UTC)
    assert store.plan_state("plan-1") == PlanState.START_MISSED and forgotten == [] and events(store) == []

def test_other_admin_can_schedule_with_credentials_entered_by_first(cmds, store, vault):
    cmds.save_plan(make_plan(), MAE)
    cmds.enter_credentials("plan-1", {"pve_token": SECRET}, MAE)
    cmds.schedule("plan-1", KIM)
    assert vault.entered_by("plan-1", "pve_token") == "Mae"
    assert [(k, a) for k, _, a in events(store)] == [
        ("plan_saved", "Mae"), ("credentials_entered", "Mae"), ("plan_scheduled", "Kim")
    ]

def test_concurrent_schedule_one_wins_one_conflict(cmds, store):
    put(store, PlanState.DRAFT)
    barrier = threading.Barrier(2)
    results: list[object] = []

    def go(admin):
        barrier.wait(timeout=5)
        try:
            results.append(cmds.schedule("plan-1", admin))
        except Conflict as exc:
            results.append(exc)

    threads = [threading.Thread(target=go, args=(a,)) for a in (MAE, KIM)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=10)
    assert sorted(type(r).__name__ for r in results) == ["Conflict", "PlanState"]
    assert [k for k, _, _ in events(store)] == ["plan_scheduled"]
    assert store.plan_state("plan-1") == PlanState.SCHEDULED

def test_lost_compare_and_set_raises_conflict_with_fresh_state_and_no_event(cmds, store, monkeypatch):
    put(store, PlanState.DRAFT)

    def lose(plan_id, allowed_from, to):
        store.set_plan_state(plan_id, PlanState.RUNNING)  # someone else moved the plan in between
        return False

    monkeypatch.setattr(store, "transition_plan", lose)
    with pytest.raises(Conflict, match="Plan hat inzwischen den Zustand läuft."):
        cmds.schedule("plan-1", MAE)
    assert events(store) == []


# -- enter_credentials -------------------------------------------------------------------------------------------

def test_enter_credentials_stores_in_vault_records_event_and_forgets(cmds, store, vault, forgotten):
    put(store, PlanState.WAITING_FOR_CREDENTIALS)
    assert cmds.enter_credentials("plan-1", {"pve_token": SECRET}, MAE) == ["pve_token"]
    assert vault.get("plan-1", "pve_token").reveal() == SECRET and vault.entered_by("plan-1", "pve_token") == "Mae"
    assert events(store) == [("credentials_entered", "Zugangsdaten eingegeben von Mae: pve_token.", "Mae")]
    assert forgotten == ["plan-1"]

def test_enter_credentials_lists_sorted_keys(cmds, store, vault):
    plan = replace(make_plan(), required_credentials=("zeta", "alpha"))
    put(store, PlanState.DRAFT, plan)
    assert cmds.enter_credentials("plan-1", {"zeta": "Zz-9731-x", "alpha": "Qq-4417-y"}, MAE) == ["alpha", "zeta"]
    assert events(store)[0][1] == "Zugangsdaten eingegeben von Mae: alpha, zeta."

@pytest.mark.parametrize("state", [s for s in PlanState if s not in (PlanState.DONE, PlanState.CANCELLED)])
def test_enter_credentials_allowed_unless_done_or_cancelled(cmds, store, state):
    put(store, state)
    cmds.enter_credentials("plan-1", {"pve_token": SECRET}, MAE)

@pytest.mark.parametrize("state", [PlanState.DONE, PlanState.CANCELLED])
def test_enter_credentials_rejected_when_finished(cmds, store, vault, forgotten, state):
    put(store, state)
    with pytest.raises(Conflict):
        cmds.enter_credentials("plan-1", {"pve_token": SECRET}, MAE)
    assert vault.missing("plan-1", ["pve_token"]) == ["pve_token"] and events(store) == [] and forgotten == []

def test_enter_credentials_unknown_key_is_invalid_and_stores_nothing(cmds, store, vault, forgotten):
    put(store, PlanState.DRAFT)
    with pytest.raises(Invalid) as e:
        cmds.enter_credentials("plan-1", {"pve_token": SECRET, "unbekannt": "x"}, MAE)
    assert e.value.errors == ["Unbekannte Zugangsdaten-Schlüssel: 1 Stück."]
    assert vault.missing("plan-1", ["pve_token"]) == ["pve_token"] and events(store) == [] and forgotten == []

def test_enter_credentials_empty_value_is_invalid_and_stores_nothing(cmds, store, vault):
    plan = replace(make_plan(), required_credentials=("a", "b"))
    put(store, PlanState.DRAFT, plan)
    with pytest.raises(Invalid) as e:
        cmds.enter_credentials("plan-1", {"a": SECRET, "b": ""}, MAE)
    assert any("b" in x for x in e.value.errors) and vault.missing("plan-1", ["a", "b"]) == ["a", "b"]

def test_enter_credentials_without_values_is_invalid(cmds, store):
    put(store, PlanState.DRAFT)
    with pytest.raises(Invalid):
        cmds.enter_credentials("plan-1", {}, MAE)

def test_enter_credentials_unknown_plan_is_not_found(cmds):
    with pytest.raises(NotFound):
        cmds.enter_credentials("nope", {"pve_token": SECRET}, MAE)

def test_credentials_values_never_in_events_or_errors(cmds, store):
    put(store, PlanState.DRAFT)
    with pytest.raises(Invalid) as e:
        cmds.enter_credentials("plan-1", {"unbekannt": SECRET}, MAE)
    assert SECRET not in str(e.value) and SECRET not in " ".join(e.value.errors)
    assert all(SECRET not in ev.message for ev in store.events("plan-1"))
    cmds.enter_credentials("plan-1", {"pve_token": SECRET}, MAE)
    assert all(SECRET not in ev.message for ev in store.events("plan-1"))


def test_unknown_credential_key_is_never_echoed(cmds, store, vault, forgotten):
    # key and value swapped by the client: the "key" is the secret
    put(store, PlanState.DRAFT)
    with pytest.raises(Invalid) as e:
        cmds.enter_credentials("plan-1", {SECRET: "pve_token", "Zweiter-Geheimer-Wert": "x"}, MAE)
    assert e.value.errors == ["Unbekannte Zugangsdaten-Schlüssel: 2 Stück."]
    assert SECRET not in str(e.value) and "Zweiter-Geheimer-Wert" not in str(e.value)
    assert vault.missing("plan-1", ["pve_token"]) == ["pve_token"] and events(store) == [] and forgotten == []


# -- resume ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("state", sorted(RESUMABLE))
def test_resume_starts_plan_and_records_event(cmds, store, started, state):
    put(store, state)
    assert cmds.resume("plan-1", KIM) == store.plan_state("plan-1")
    assert started == ["plan-1"]
    assert events(store) == [("plan_resume_requested", "Fortsetzen angefordert von Kim.", "Kim")]

@pytest.mark.parametrize("state", sorted(set(PlanState) - RESUMABLE))
def test_resume_rejected_in_other_states(cmds, store, started, state):
    put(store, state)
    with pytest.raises(Conflict):
        cmds.resume("plan-1", MAE)
    assert started == [] and events(store) == []

@pytest.mark.parametrize("vm_state", [VmState.FAILED, VmState.NEEDS_ADMIN])
def test_resume_rejected_while_a_vm_needs_admin(cmds, store, started, vm_state):
    put(store, PlanState.HALTED); store.set_vm_state("plan-1", "w1-vm1", vm_state)
    with pytest.raises(Conflict, match="w1-vm1"):
        cmds.resume("plan-1", MAE)
    assert started == [] and events(store) == []

def test_resume_allowed_with_done_vms(cmds, store, started):
    put(store, PlanState.PAUSED_WINDOW_END); store.set_vm_state("plan-1", "w1-vm1", VmState.DONE)
    cmds.resume("plan-1", MAE)
    assert started == ["plan-1"]

def test_resume_unknown_plan_is_not_found(cmds):
    with pytest.raises(NotFound, match="Unbekannter Plan: nope"):
        cmds.resume("nope", MAE)


@pytest.mark.parametrize("state", sorted(RESUMABLE))
def test_resume_after_window_end_is_rejected_without_event_or_start(make_cmds, store, started, state, clock):
    put(store, state, make_plan(window_start="2026-12-31T22:00", window_end="2027-01-01T06:00"))
    clock.set_local("2027-01-01T06:00")  # the end itself already counts as ended
    with pytest.raises(Conflict) as e:
        make_cmds().resume("plan-1", MAE)
    assert str(e.value) == "Wartungsfenster ist vorbei – Plan kann nicht fortgesetzt werden."
    assert store.plan_state("plan-1") == state and started == [] and events(store) == []

@pytest.mark.parametrize("state", sorted(RESUMABLE))
def test_resume_with_open_window_starts(make_cmds, store, started, state, clock):
    put(store, state, make_plan(window_start="2026-12-31T22:00", window_end="2027-01-01T06:00"))
    clock.set_local("2027-01-01T05:59")
    make_cmds().resume("plan-1", MAE)
    assert started == ["plan-1"] and [k for k, _, _ in events(store)] == ["plan_resume_requested"]

def test_resume_takes_the_command_lock(make_cmds, store, started):
    cmds = make_cmds()
    put(store, PlanState.HALTED)
    done = threading.Event()
    with cmds._lock:
        t = threading.Thread(target=lambda: (cmds.resume("plan-1", MAE), done.set()))
        t.start()
        assert not done.wait(0.3)  # blocked while the lock is held
        assert started == []
    t.join(timeout=10)
    assert done.is_set() and started == ["plan-1"]


def test_conflict_texts_show_german_state_labels(cmds, store, vault):
    put(store, PlanState.PAUSED_WINDOW_END)
    with pytest.raises(Conflict, match=r"^Plan hat den Zustand pausiert \(Fenster zu Ende\) und kann nicht mehr geändert werden.$"):
        cmds.save_plan(make_plan(), MAE)
    put(store, PlanState.DONE, replace(make_plan(), plan_id="plan-2"))
    with pytest.raises(Conflict, match=r"^Plan hat den Zustand fertig; Zugangsdaten werden nicht mehr gebraucht.$"):
        cmds.enter_credentials("plan-2", {"pve_token": SECRET}, MAE)
    put(store, PlanState.RUNNING, replace(make_plan(), plan_id="plan-3"))
    with pytest.raises(Conflict, match=r"^Plan hat den Zustand läuft und kann nicht fortgesetzt werden.$"):
        cmds.resume("plan-3", MAE)


# -- reset_vm ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("vm_state", [VmState.FAILED, VmState.NEEDS_ADMIN])
def test_reset_vm_resets_and_records_event(cmds, store, vm_state):
    put(store, PlanState.HALTED); store.set_vm_state("plan-1", "w1-vm1", vm_state)
    assert cmds.reset_vm("plan-1", "w1-vm1", KIM) is None
    assert store.vm_state("plan-1", "w1-vm1") == VmState.PENDING
    assert events(store) == [(
        "vm_reset",
        "VM w1-vm1 zurückgesetzt von Kim: beginnt beim Fortsetzen von vorn. "
        "Reste früherer Versuche auf der Proxmox-Seite vorher prüfen.",
        "Kim",
    )]

@pytest.mark.parametrize("vm_state", [VmState.PENDING, VmState.RUNNING, VmState.DONE, VmState.DONE_WITH_REWORK])
def test_reset_vm_requires_failed_or_needs_admin(cmds, store, vm_state):
    put(store, PlanState.HALTED); store.set_vm_state("plan-1", "w1-vm1", vm_state)
    with pytest.raises(Conflict):
        cmds.reset_vm("plan-1", "w1-vm1", MAE)
    assert store.vm_state("plan-1", "w1-vm1") == vm_state and events(store) == []

def test_reset_vm_rejected_while_plan_running(cmds, store):
    put(store, PlanState.RUNNING); store.set_vm_state("plan-1", "w1-vm1", VmState.FAILED)
    with pytest.raises(Conflict):
        cmds.reset_vm("plan-1", "w1-vm1", MAE)
    assert store.vm_state("plan-1", "w1-vm1") == VmState.FAILED and events(store) == []

def test_reset_vm_unknown_vm_is_not_found_and_writes_nothing(cmds, store):
    put(store, PlanState.HALTED)
    with pytest.raises(NotFound, match="nope"):
        cmds.reset_vm("plan-1", "nope", MAE)
    assert store.vm_states("plan-1") == {} and events(store) == []

def test_reset_vm_unknown_plan_is_not_found(cmds):
    with pytest.raises(NotFound, match="Unbekannter Plan: nope"):
        cmds.reset_vm("nope", "w1-vm1", MAE)


# -- cancel ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("state", sorted(CANCELLABLE))
def test_cancel_cancels_clears_vault_and_forgets(cmds, store, vault, forgotten, state):
    put(store, state); vault.put("plan-1", "pve_token", SECRET, "Mae")
    assert cmds.cancel("plan-1", KIM) == PlanState.CANCELLED
    assert store.plan_state("plan-1") == PlanState.CANCELLED
    assert vault.missing("plan-1", ["pve_token"]) == ["pve_token"] and forgotten == ["plan-1"]
    assert events(store) == [("plan_cancelled", "Plan abgebrochen von Kim.", "Kim")]

def test_cancel_running_plan_is_rejected_with_text(cmds, store, vault, forgotten):
    put(store, PlanState.RUNNING); vault.put("plan-1", "pve_token", SECRET, "Mae")
    with pytest.raises(Conflict, match="Ein laufender Plan kann in dieser Version nicht abgebrochen werden."):
        cmds.cancel("plan-1", MAE)
    assert store.plan_state("plan-1") == PlanState.RUNNING
    assert vault.missing("plan-1", ["pve_token"]) == [] and events(store) == [] and forgotten == []

@pytest.mark.parametrize("state", [PlanState.DONE, PlanState.CANCELLED])
def test_cancel_finished_plan_is_rejected_with_state(cmds, store, state):
    put(store, state)
    with pytest.raises(Conflict, match=f"Plan hat inzwischen den Zustand {PLAN_STATE_LABELS[state]}."):
        cmds.cancel("plan-1", MAE)
    assert events(store) == []

def test_cancel_unknown_plan_is_not_found(cmds):
    with pytest.raises(NotFound, match="Unbekannter Plan: nope"):
        cmds.cancel("nope", MAE)


# -- reschedule ------------------------------------------------------------------------------------------------
# The clock fixture stands at 2027-01-01 01:00 Berlin time.

OLD = make_plan(window_start="2026-12-31T22:00", window_end="2027-01-01T00:30")
NEW_WINDOW = make_plan(window_start="2027-01-02T22:00", window_end="2027-01-03T06:00").window


def test_reschedulable_states():
    assert RESCHEDULABLE == {PlanState.HALTED, PlanState.PAUSED_WINDOW_END, PlanState.START_MISSED}


@pytest.mark.parametrize("state", sorted(RESCHEDULABLE))
def test_reschedule_sets_new_window_and_schedules(cmds, store, forgotten, started, state):
    put(store, state, OLD)
    assert cmds.reschedule("plan-1", NEW_WINDOW, KIM) == PlanState.SCHEDULED
    assert store.plan_state("plan-1") == PlanState.SCHEDULED
    assert store.load_plan("plan-1") == replace(OLD, window=NEW_WINDOW)
    assert forgotten == ["plan-1"] and started == []  # the scheduler starts it when the new window opens
    assert events(store) == [
        (
            "plan_rescheduled",
            "Plan neu eingeplant von Kim für 2027-01-02T22:00:00 bis 2027-01-03T06:00:00 (Europe/Berlin): "
            "Eingriffe an der Quellseite genehmigt. (Fehlerverhalten: halt_and_wait)",
            "Kim",
        )
    ]


def test_reschedule_keeps_started_at_and_finished_vms(cmds, store):
    put(store, PlanState.PAUSED_WINDOW_END, OLD)
    store.mark_started("plan-1", datetime(2026, 12, 31, 21, 0, tzinfo=UTC))
    store.set_vm_state("plan-1", "w1-vm1", VmState.DONE)
    cmds.reschedule("plan-1", NEW_WINDOW, MAE)
    assert store.started_at("plan-1") == datetime(2026, 12, 31, 21, 0, tzinfo=UTC)
    assert store.vm_state("plan-1", "w1-vm1") == VmState.DONE
    # Still counts as started: the half-migrated plan cannot be edited afterwards.
    with pytest.raises(Conflict, match="schon gestartet"):
        cmds.save_plan(replace(OLD, window=NEW_WINDOW), MAE)


@pytest.mark.parametrize("state", sorted(set(PlanState) - RESCHEDULABLE))
def test_reschedule_rejected_in_other_states(cmds, store, forgotten, state):
    put(store, state, OLD)
    with pytest.raises(Conflict) as e:
        cmds.reschedule("plan-1", NEW_WINDOW, MAE)
    assert str(e.value) == f"Plan hat den Zustand {PLAN_STATE_LABELS[state]} und kann nicht neu eingeplant werden."
    assert store.load_plan("plan-1") == OLD and store.plan_state("plan-1") == state
    assert forgotten == [] and events(store) == []


@pytest.mark.parametrize("vm_state", [VmState.FAILED, VmState.NEEDS_ADMIN])
def test_reschedule_rejected_while_a_vm_needs_admin(cmds, store, vm_state):
    put(store, PlanState.HALTED, OLD); store.set_vm_state("plan-1", "w1-vm1", vm_state)
    with pytest.raises(Conflict, match="w1-vm1"):
        cmds.reschedule("plan-1", NEW_WINDOW, MAE)
    assert store.plan_state("plan-1") == PlanState.HALTED and events(store) == []


def test_reschedule_invalid_window_is_invalid_and_changes_nothing(cmds, store):
    put(store, PlanState.PAUSED_WINDOW_END, OLD)
    backwards = replace(NEW_WINDOW, end_local=NEW_WINDOW.start_local)
    with pytest.raises(Invalid) as e:
        cmds.reschedule("plan-1", backwards, MAE)
    assert e.value.errors == ["Das Ende des Wartungsfensters muss nach dem Start liegen."]
    assert store.load_plan("plan-1") == OLD and store.plan_state("plan-1") == PlanState.PAUSED_WINDOW_END


def test_reschedule_without_steps_is_rejected(make_cmds, store):
    put(store, PlanState.PAUSED_WINDOW_END, OLD)
    with pytest.raises(Conflict, match="Plan 4"):
        make_cmds(steps_available=False).reschedule("plan-1", NEW_WINDOW, MAE)
    assert store.plan_state("plan-1") == PlanState.PAUSED_WINDOW_END


def test_reschedule_with_profile_of_other_customer_is_rejected(tmp_path, store, vault, forgotten, started, clock):
    profiles = ProfileStore(tmp_path / "other.json")
    profiles.save(replace(make_profile(), customer_id="kunde-2"))
    c = PlanCommands(store, vault, profiles, forgotten.append, started.append, logging.getLogger("t"), True, clock)
    put(store, PlanState.PAUSED_WINDOW_END, OLD)
    with pytest.raises(Conflict, match="Kundenprofil passt nicht zum Plan"):
        c.reschedule("plan-1", NEW_WINDOW, MAE)
    assert store.plan_state("plan-1") == PlanState.PAUSED_WINDOW_END


def test_reschedule_lost_compare_and_set_raises_conflict_without_event(cmds, store, monkeypatch):
    put(store, PlanState.HALTED, OLD)
    monkeypatch.setattr(store, "replace_plan_if", lambda *a: False)
    with pytest.raises(Conflict, match="inzwischen"):
        cmds.reschedule("plan-1", NEW_WINDOW, MAE)
    assert events(store) == []


def test_reschedule_unknown_plan_is_not_found(cmds):
    with pytest.raises(NotFound, match="Unbekannter Plan: nope"):
        cmds.reschedule("nope", NEW_WINDOW, MAE)


def test_reschedule_takes_the_command_lock(cmds, store):
    put(store, PlanState.HALTED, OLD)
    done = threading.Event()
    with cmds._lock:
        t = threading.Thread(target=lambda: (cmds.reschedule("plan-1", NEW_WINDOW, MAE), done.set()))
        t.start()
        assert not done.wait(0.3)
        assert store.plan_state("plan-1") == PlanState.HALTED
    t.join(5)
    assert done.is_set()


@pytest.mark.parametrize(
    "start, end, message",
    [
        ("2026-12-31T22:00", "2027-01-01T00:59", "Das Wartungsfenster ist schon vorbei."),
        ("2026-12-31T22:00", "2027-01-01T01:00", "Das Wartungsfenster ist schon vorbei."),  # the end itself counts
        ("2027-01-01T00:59", "2027-01-01T06:00", "Der Start des Wartungsfensters liegt in der Vergangenheit."),
    ],
    ids=["ended", "ends-now", "started-a-minute-ago"],
)
def test_reschedule_window_in_the_past_is_invalid_and_changes_nothing(cmds, store, start, end, message):
    put(store, PlanState.PAUSED_WINDOW_END, OLD)
    window = make_plan(window_start=start, window_end=end).window
    with pytest.raises(Invalid) as e:
        cmds.reschedule("plan-1", window, MAE)
    assert e.value.errors == [message]
    assert store.load_plan("plan-1") == OLD and store.plan_state("plan-1") == PlanState.PAUSED_WINDOW_END
    assert events(store) == []


def test_reschedule_window_starting_right_now_is_accepted(cmds, store):
    put(store, PlanState.PAUSED_WINDOW_END, OLD)
    window = make_plan(window_start="2027-01-01T01:00", window_end="2027-01-01T06:00").window
    assert cmds.reschedule("plan-1", window, MAE) == PlanState.SCHEDULED
