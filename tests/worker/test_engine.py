import logging
import sqlite3
import threading
from dataclasses import replace

import pytest
from fakes import FakeStep, FlakyStore, HangingRollback, fake_steps, make_plan, make_profile

from pmcore.models import FailurePolicy
from pmcore.states import PlanState, StepName, StepStatus, VmState
from pmworker.alerts import AlertEvent
from pmworker.engine import recover_after_restart
from pmworker.steps.base import StepOutcome
from pmworker.vault import CredentialVault


def test_waves_run_in_order_and_plan_finishes(engine_env):
    plan = make_plan(waves=2, vms_per_wave=2); engine_env.save(plan)
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    assert set(engine_env.vm_start_order()[:2]) == {"w1-vm1", "w1-vm2"}  # Welle 1 komplett vor Welle 2
    assert engine_env.sink.events()[0] == AlertEvent.PLAN_STARTED and engine_env.sink.events()[-1] == AlertEvent.PLAN_FINISHED

def test_max_parallel_is_respected(engine_env):
    plan = make_plan(waves=1, vms_per_wave=5, max_parallel=2); engine_env.save(plan)
    engine_env.engine.run(plan.plan_id)
    assert engine_env.max_concurrent_vms() == 2

def test_failure_lets_wave_finish_and_stops_before_next_wave(engine_env):
    plan = make_plan(waves=2, vms_per_wave=2); engine_env.save(plan); engine_env.fail("w1-vm1", "TRANSFER")
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm2") == VmState.DONE
    assert engine_env.store.vm_state(plan.plan_id, "w2-vm1") == VmState.PENDING

def test_missing_credentials_waits_and_alerts(engine_env):
    plan = make_plan(); engine_env.save(plan); engine_env.vault.clear(plan.plan_id)
    assert engine_env.engine.run(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS]

def test_no_new_vm_starts_after_window_end_running_ones_finish(engine_env):
    plan = make_plan(waves=1, vms_per_wave=3, max_parallel=1, window_minutes=60); engine_env.save(plan)
    engine_env.advance_clock_when_vm_finishes("w1-vm1", minutes=61)
    assert engine_env.engine.run(plan.plan_id) == PlanState.PAUSED_WINDOW_END
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm1") == VmState.DONE
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm2") == VmState.PENDING

def test_resume_skips_vms_already_done(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm1", VmState.DONE)
    engine_env.engine.run(plan.plan_id)
    assert engine_env.runs_for("w1-vm1") == 0

def test_restart_without_credentials_never_rolls_back(engine_env):
    plan = make_plan(); engine_env.save(plan, state=PlanState.RUNNING)
    engine_env.store.set_step(plan.plan_id, "w1-vm1", StepName.SHUTDOWN_SOURCE, StepStatus.DONE)
    engine_env.store.set_step(plan.plan_id, "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    fresh_vault = CredentialVault()  # Neustart: RAM leer
    assert recover_after_restart(engine_env.store, engine_env.alerts) == [plan.plan_id]
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.rollback.calls == []
    assert engine_env.engine_with(vault=fresh_vault).run(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.rollback.calls == []

def test_secret_never_reaches_disk_after_full_run(engine_env, tmp_path):
    secret = "S3cr3t-Wert-4711"
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan)
    engine_env.vault.put(plan.plan_id, "pve_token", secret, entered_by="admin-a")
    engine_env.log_to_file(tmp_path / "worker.log")  # Logger mit RedactingFilter
    engine_env.steps_log_text(f"login mit {secret}"); engine_env.fail("w1-vm2", "VERIFY", message=f"pw {secret} abgelehnt")
    engine_env.engine.run(plan.plan_id); engine_env.store.close()
    for f in [engine_env.db_path, tmp_path / "worker.log", *engine_env.db_path.parent.glob("*.sqlite-*")]:
        assert secret.encode() not in f.read_bytes()
    assert all(secret not in a.message for a in engine_env.sink.alerts)


# --- F2: credentials leave RAM once the plan is DONE ---------------------------------------------------------


def test_credentials_are_cleared_once_the_plan_is_done(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan)
    assert engine_env.vault.missing(plan.plan_id, plan.required_credentials) == []
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    assert engine_env.vault.missing(plan.plan_id, plan.required_credentials) == list(plan.required_credentials)
    with pytest.raises(KeyError):
        engine_env.vault.entered_by(plan.plan_id, "pve_token")

def test_credentials_of_other_plans_survive_a_done_plan(engine_env):
    plan = make_plan(); engine_env.save(plan)
    engine_env.vault.put("other-plan", "pve_token", "S3cr3t-andere", entered_by="admin-a")
    engine_env.engine.run(plan.plan_id)
    assert engine_env.vault.missing("other-plan", ["pve_token"]) == []

def test_secret_is_still_redacted_in_the_done_event_and_alert(engine_env, tmp_path):
    secret = "S3cr3t-Wert-4711"
    plan = make_plan(); engine_env.save(plan)
    engine_env.vault.put(plan.plan_id, "pve_token", secret, entered_by="admin-a")
    engine_env.steps_log_text(f"login mit {secret}")
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE  # the clear comes after the DONE event and alert
    engine_env.store.close()
    for f in [engine_env.db_path, *engine_env.db_path.parent.glob("*.sqlite-*")]:
        assert secret.encode() not in f.read_bytes()
    assert all(secret not in a.message for a in engine_env.sink.alerts)

def test_credentials_are_cleared_even_if_the_done_write_fails(engine_env):
    plan = make_plan(); engine_env.save(plan)
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("set_plan_state", when=lambda plan_id, state: state == PlanState.DONE)
    assert engine_env.engine_with(store=flaky).run(plan.plan_id) == PlanState.HALTED
    assert engine_env.vault.missing(plan.plan_id, plan.required_credentials) == list(plan.required_credentials)

def test_halted_plan_keeps_its_credentials_for_resume(engine_env):
    plan = make_plan(); engine_env.save(plan); engine_env.fail("w1-vm1", "TRANSFER")
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.vault.missing(plan.plan_id, plan.required_credentials) == []

def test_paused_plan_keeps_its_credentials_for_resume(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2, max_parallel=1, window_minutes=60); engine_env.save(plan)
    engine_env.advance_clock_when_vm_finishes("w1-vm1", minutes=61)
    assert engine_env.engine.run(plan.plan_id) == PlanState.PAUSED_WINDOW_END
    assert engine_env.vault.missing(plan.plan_id, plan.required_credentials) == []


# --- R22/R23: submission, window end, failure precedence ---------------------------------------


def test_window_end_is_checked_before_the_first_vm_of_the_next_wave(engine_env):
    plan = make_plan(waves=2, vms_per_wave=1, window_minutes=60); engine_env.save(plan)
    engine_env.advance_clock_when_vm_finishes("w1-vm1", minutes=61)
    assert engine_env.engine.run(plan.plan_id) == PlanState.PAUSED_WINDOW_END
    assert engine_env.runs_for("w2-vm1") == 0
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.PLAN_HALTED]
    assert engine_env.sink.alerts[-1].message == "Wartungsfenster beendet"

def test_window_already_over_starts_no_vm_at_all(engine_env):
    plan = make_plan(waves=1, vms_per_wave=3, max_parallel=3, window_minutes=60); engine_env.save(plan)
    engine_env.clock.set_local("2027-01-10T00:30")
    assert engine_env.engine.run(plan.plan_id) == PlanState.PAUSED_WINDOW_END
    assert engine_env.vm_start_order() == []  # the check is per VM, not once per wave

def test_no_window_never_pauses(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2, window=None); engine_env.save(plan)
    engine_env.clock.set_local("2030-01-01T00:00")
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE

def test_failure_beats_window_end(engine_env):
    plan = make_plan(waves=1, vms_per_wave=3, max_parallel=1, window_minutes=60); engine_env.save(plan)
    engine_env.fail("w1-vm1", "VERIFY"); engine_env.advance_clock_when_vm_finishes("w1-vm1", minutes=61)
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.sink.events()[-1] == AlertEvent.PLAN_HALTED
    assert engine_env.sink.alerts[-1].message != "Wartungsfenster beendet"

def test_no_vm_is_submitted_after_a_failure_even_in_the_same_wave(engine_env):
    plan = make_plan(waves=1, vms_per_wave=3, max_parallel=1); engine_env.save(plan)
    engine_env.fail("w1-vm1", "TRANSFER")
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.vm_start_order() == ["w1-vm1"]
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.HALTED
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.VM_FAILED, AlertEvent.PLAN_HALTED]


# --- R24: refusals -------------------------------------------------------------------------------


@pytest.mark.parametrize("state", [PlanState.DRAFT, PlanState.DONE, PlanState.CANCELLED, PlanState.START_MISSED])
def test_run_refuses_terminal_and_unstarted_states_without_side_effects(engine_env, state):
    plan = make_plan(); engine_env.save(plan, state=state)
    assert engine_env.engine.run(plan.plan_id) == state
    assert engine_env.store.plan_state(plan.plan_id) == state
    assert engine_env.vm_start_order() == []
    assert engine_env.sink.alerts == [] and engine_env.store.events(plan.plan_id) == []
    assert engine_env.store.started_at(plan.plan_id) is None

def test_second_run_of_the_same_plan_is_refused_while_the_first_runs(engine_env):
    plan = make_plan(); engine_env.save(plan)
    entered, release = threading.Event(), threading.Event()

    class BlockingStep(FakeStep):
        def run(self, ctx):
            entered.set()
            release.wait(10)
            return StepOutcome(ok=True)

    engine = engine_env.engine_with(step_factory=lambda vm: [BlockingStep(StepName.PRECHECK, timeout_s=15)])
    results: list[PlanState] = []
    thread = threading.Thread(target=lambda: results.append(engine.run(plan.plan_id)))
    thread.start()
    try:
        assert entered.wait(5)
        assert engine.run(plan.plan_id) == PlanState.RUNNING  # refused, state unchanged
        assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED]
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and results == [PlanState.DONE]
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.PLAN_FINISHED]
    assert engine_env.runs_for("w1-vm1") == 0  # the custom factory was used, not the fixture's


# --- R25: start marker and resume ---------------------------------------------------------------


def test_resume_marks_started_once_and_announces_continuation(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2, max_parallel=1, window_minutes=60); engine_env.save(plan)
    engine_env.advance_clock_when_vm_finishes("w1-vm1", minutes=61)
    assert engine_env.engine.run(plan.plan_id) == PlanState.PAUSED_WINDOW_END
    first_start = engine_env.store.started_at(plan.plan_id)
    assert first_start is not None
    engine_env.clock.set_local("2027-01-09T22:30")  # a different time, still inside the window
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    assert engine_env.store.started_at(plan.plan_id) == first_start
    started = [a for a in engine_env.sink.alerts if a.event == AlertEvent.PLAN_STARTED]
    assert len(started) == 2
    assert "fortgesetzt" not in started[0].message and "fortgesetzt" in started[1].message
    assert engine_env.runs_for("w1-vm1") == 1  # DONE VM is skipped on resume


def test_stale_start_marker_from_an_earlier_window_is_replaced_by_a_fresh_start(engine_env):
    plan = make_plan(window_start="2027-01-16T22:00", window_end="2027-01-17T05:00")
    engine_env.save(plan, PlanState.SCHEDULED)
    engine_env.store.mark_started(plan.plan_id, engine_env.utc("2027-01-09T22:00"))  # earlier window
    engine_env.clock.set_local("2027-01-16T22:05")
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    assert engine_env.store.started_at(plan.plan_id) == engine_env.clock.now()
    started = [a for a in engine_env.sink.alerts if a.event == AlertEvent.PLAN_STARTED]
    assert len(started) == 1 and "fortgesetzt" not in started[0].message


def test_finished_alert_counts_moved_and_rework_vms(engine_env):
    plan = make_plan(waves=1, vms_per_wave=3); engine_env.save(plan)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm1", VmState.DONE_WITH_REWORK)
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    message = engine_env.sink.alerts[-1].message
    assert "3 VMs umgezogen" in message and "1 mit Nacharbeit" in message


# --- R26: unexpected exceptions ------------------------------------------------------------------


def test_raising_step_factory_makes_vm_needs_admin_and_halts_plan(engine_env):
    secret = "Geheim-Fabrik-99"
    plan = make_plan(waves=1, vms_per_wave=2, max_parallel=1); engine_env.save(plan)
    engine_env.vault.put(plan.plan_id, "pve_token", secret, entered_by="admin-a")

    def factory(vm):
        if vm.vm_key == "w1-vm1":
            raise RuntimeError(f"kaputt {secret}")
        return fake_steps()

    assert engine_env.engine_with(step_factory=factory).run(plan.plan_id) == PlanState.HALTED
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm1") == VmState.NEEDS_ADMIN
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm2") == VmState.PENDING
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.VM_FAILED, AlertEvent.PLAN_HALTED]
    assert all(secret not in a.message for a in engine_env.sink.alerts)
    assert "kaputt" in engine_env.sink.alerts[1].message

def test_engine_level_error_halts_plan_and_never_leaves_it_running(engine_env):
    plan = make_plan(); engine_env.save(plan)

    def broken_lookup(customer_id):
        raise RuntimeError("Profil kaputt")

    engine = engine_env.engine_with(profile_lookup=broken_lookup)
    assert engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.HALTED
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.PLAN_HALTED]
    assert "Profil kaputt" in engine_env.sink.alerts[-1].message
    assert engine_env.vm_start_order() == []


# --- R27: per-VM context -------------------------------------------------------------------------


def test_each_vm_gets_its_own_context_and_policy_comes_from_profile(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan)
    seen = []
    credentials = []

    class SpyStep(FakeStep):
        def run(self, ctx):
            seen.append(ctx)
            credentials.append(ctx.credential("pve_token").reveal())  # read while running: DONE clears the vault
            return StepOutcome(ok=True)

    engine = engine_env.engine_with(step_factory=lambda vm: [SpyStep(StepName.PRECHECK, timeout_s=5)])
    assert engine.run(plan.plan_id) == PlanState.DONE
    assert len(seen) == 2
    assert seen[0].cancel is not seen[1].cancel and seen[0].shared is not seen[1].shared
    assert all(c.log.name.startswith(engine_env.logger.name) for c in seen)
    assert credentials == ["test-credential-value"] * 2


# --- R28: safety, never restart FAILED / NEEDS_ADMIN VMs ------------------------------------------


def test_vm_stored_failed_halts_plan_and_runs_nothing(engine_env):
    plan = make_plan(waves=2, vms_per_wave=2); engine_env.save(plan)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm1", VmState.FAILED)
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.vm_start_order() == []
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm1") == VmState.FAILED
    assert engine_env.sink.events()[-1] == AlertEvent.PLAN_HALTED
    assert "w1-vm1" in engine_env.sink.alerts[-1].message

@pytest.mark.parametrize("bad", [VmState.FAILED, VmState.NEEDS_ADMIN])
def test_failed_vm_of_an_earlier_wave_blocks_later_waves(engine_env, bad):
    plan = make_plan(waves=2, vms_per_wave=2); engine_env.save(plan, state=PlanState.HALTED)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm1", bad)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm2", VmState.DONE)
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.vm_start_order() == []
    assert engine_env.rollback.calls == []

def test_running_vm_is_resumed_and_pending_vm_runs(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan, state=PlanState.WAITING_FOR_CREDENTIALS)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm1", VmState.RUNNING)
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    assert engine_env.runs_for("w1-vm1") == 1 and engine_env.runs_for("w1-vm2") == 1


# --- recover_after_restart -----------------------------------------------------------------------


def test_recover_only_touches_running_and_scheduled_plans(engine_env):
    # R40: a SCHEDULED plan that needs credentials is parked as well (spec 7.7: restart before the start time).
    base = make_plan()
    plans = {
        "plan-1": PlanState.RUNNING,
        "plan-2": PlanState.HALTED,
        "plan-3": PlanState.SCHEDULED,
        "plan-4": PlanState.PAUSED_WINDOW_END,
        "plan-5": PlanState.RUNNING,
    }
    for plan_id, state in plans.items():
        engine_env.save(replace(base, plan_id=plan_id), state=state)
    engine_env.store.set_vm_state("plan-1", "w1-vm1", VmState.RUNNING)
    engine_env.store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1", "plan-3", "plan-5"]
    after = dict(engine_env.store.list_plans())
    waiting = PlanState.WAITING_FOR_CREDENTIALS
    assert after == {**plans, "plan-1": waiting, "plan-3": waiting, "plan-5": waiting}
    assert engine_env.store.vm_state("plan-1", "w1-vm1") == VmState.RUNNING
    assert engine_env.store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.RUNNING
    assert [(a.event, a.plan_id, a.customer_id) for a in engine_env.sink.alerts] == [
        (AlertEvent.WAITING_FOR_CREDENTIALS, "plan-1", "kunde-1"),
        (AlertEvent.WAITING_FOR_CREDENTIALS, "plan-3", "kunde-1"),
        (AlertEvent.WAITING_FOR_CREDENTIALS, "plan-5", "kunde-1"),
    ]
    assert [e.kind for e in engine_env.store.events("plan-1")] == ["waiting_for_credentials"]
    assert engine_env.store.events("plan-2") == []
    assert engine_env.rollback.calls == []

def test_recover_with_no_running_plan_returns_empty(engine_env):
    engine_env.save(make_plan(), state=PlanState.HALTED)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == []
    assert engine_env.sink.alerts == []


# --- R38: rollback time limit is passed through to run_vm ----------------------------------------


def test_engine_passes_rollback_timeout_to_the_pipeline(engine_env):
    plan = make_plan(); engine_env.save(plan); engine_env.fail("w1-vm1", "VERIFY")
    rb = HangingRollback("stop_and_detach_new")
    engine = engine_env.engine_with(
        rollback=rb,
        profile_lookup=lambda customer_id: make_profile(FailurePolicy.RESTART_SOURCE_AND_HALT),
        rollback_timeout_s=0.2,
    )
    try:
        assert engine.run(plan.plan_id) == PlanState.HALTED
    finally:
        rb.release.set()
        assert rb.finished.wait(10)
    assert rb.calls == ["stop_and_detach_new"]
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm1") == VmState.NEEDS_ADMIN
    assert engine_env.sink.events() == [
        AlertEvent.PLAN_STARTED, AlertEvent.VM_FAILED, AlertEvent.VM_FAILED, AlertEvent.PLAN_HALTED,
    ]
    assert "Rücksetzen hängt" in engine_env.sink.alerts[2].message


# --- I3 / R39 and R42: recover_after_restart handles every plan on its own and never raises ---------------


def _break_plan_json(store, plan_id):
    with store._conn:  # Probe C: a stored plan that no longer loads (KeyError 'window')
        store._conn.execute("UPDATE plans SET plan_json = ? WHERE plan_id = ?", ('{"plan_id": "x"}', plan_id))


def test_recover_parks_and_alerts_a_plan_that_cannot_be_loaded_and_the_others(engine_env):
    base = make_plan()
    engine_env.save(replace(base, plan_id="plan-1"), PlanState.RUNNING)
    engine_env.save(replace(base, plan_id="plan-2"), PlanState.RUNNING)
    _break_plan_json(engine_env.store, "plan-1")
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1", "plan-2"]
    assert dict(engine_env.store.list_plans()) == {
        "plan-1": PlanState.WAITING_FOR_CREDENTIALS, "plan-2": PlanState.WAITING_FOR_CREDENTIALS,
    }
    assert [(a.event, a.plan_id, a.customer_id) for a in engine_env.sink.alerts] == [
        (AlertEvent.WAITING_FOR_CREDENTIALS, "plan-1", "?"),
        (AlertEvent.WAITING_FOR_CREDENTIALS, "plan-2", "kunde-1"),
    ]
    assert [e.kind for e in engine_env.store.events("plan-1")] == ["waiting_for_credentials"]


def test_recover_alerts_even_if_the_store_write_fails_and_goes_on(engine_env, caplog):
    secret = "Geheim-Recover-42"
    base = make_plan()
    engine_env.save(replace(base, plan_id="plan-1"), PlanState.RUNNING)
    engine_env.save(replace(base, plan_id="plan-2"), PlanState.RUNNING)
    engine_env.vault.put("plan-1", "pve_token", secret, entered_by="admin-a")  # only to prove the redaction
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("set_plan_state", when=lambda plan_id, state: plan_id == "plan-1",
                    exc=RuntimeError(f"db kaputt {secret}"))
    log = logging.getLogger("test.recover")
    with caplog.at_level(logging.ERROR, logger="test.recover"):
        assert recover_after_restart(flaky, engine_env.alerts, log=log) == ["plan-2"]
    assert engine_env.store.plan_state("plan-1") == PlanState.RUNNING
    assert engine_env.store.plan_state("plan-2") == PlanState.WAITING_FOR_CREDENTIALS
    assert [a.plan_id for a in engine_env.sink.alerts] == ["plan-1", "plan-2"]
    assert engine_env.sink.alerts[0].message.endswith("(Speichern im Zustandsspeicher fehlgeschlagen)")
    assert not engine_env.sink.alerts[1].message.endswith("(Speichern im Zustandsspeicher fehlgeschlagen)")
    assert caplog.records and all(r.exc_info is None for r in caplog.records)
    assert secret not in caplog.text and "***" in caplog.text


def test_recover_never_raises_even_if_listing_plans_fails(engine_env, monkeypatch):
    def broken():
        raise RuntimeError("db weg")

    monkeypatch.setattr(engine_env.store, "list_plans", broken)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == []


# --- I4 / R40: a restart before the start time parks SCHEDULED plans ------------------------------------


def test_recover_parks_scheduled_plan_only_if_it_needs_credentials(engine_env):
    base = make_plan(window_start="2027-01-10T22:00")
    engine_env.save(replace(base, plan_id="plan-1"), PlanState.SCHEDULED)
    engine_env.save(replace(base, plan_id="plan-2", required_credentials=()), PlanState.SCHEDULED)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1"]
    assert engine_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.store.plan_state("plan-2") == PlanState.SCHEDULED
    assert engine_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS]
    assert "Worker" in engine_env.sink.alerts[0].message
    assert engine_env.store.started_at("plan-1") is None


def test_second_restart_alerts_again_for_a_plan_already_waiting(engine_env):
    # R45 (spec 7.7/7.8): restart #1 parks the plan, the admin re-enters the credentials, restart #2 empties the
    # RAM vault again. Without a new alert the admin would think the plan is armed until START_MISSED.
    engine_env.save(make_plan(window_start="2027-01-10T22:00"), PlanState.SCHEDULED)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1"]
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1"]
    assert engine_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS, AlertEvent.WAITING_FOR_CREDENTIALS]
    assert "erneut" in engine_env.sink.alerts[1].message
    assert [e.kind for e in engine_env.store.events("plan-1")] == ["waiting_for_credentials"] * 2
    assert engine_env.store.started_at("plan-1") is None and engine_env.rollback.calls == []


def test_second_restart_alerts_a_waiting_plan_that_cannot_be_loaded(engine_env):
    engine_env.save(make_plan(), PlanState.WAITING_FOR_CREDENTIALS)
    _break_plan_json(engine_env.store, "plan-1")
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1"]
    assert engine_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS
    assert [(a.event, a.customer_id) for a in engine_env.sink.alerts] == [(AlertEvent.WAITING_FOR_CREDENTIALS, "?")]


def test_second_restart_alerts_a_waiting_plan_even_if_the_event_write_fails(engine_env):
    engine_env.save(make_plan(), PlanState.WAITING_FOR_CREDENTIALS)
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("append_event", when=lambda plan_id, *rest: plan_id == "plan-1", exc=RuntimeError("db kaputt"))
    assert recover_after_restart(flaky, engine_env.alerts) == ["plan-1"]
    assert engine_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.sink.alerts[0].message.endswith(STORE_NOTE)


def test_restart_does_not_alert_a_waiting_plan_that_needs_no_credentials(engine_env):
    engine_env.save(replace(make_plan(), required_credentials=()), PlanState.WAITING_FOR_CREDENTIALS)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == []
    assert engine_env.sink.alerts == [] and engine_env.store.events("plan-1") == []


def test_recover_parks_scheduled_plan_that_cannot_be_loaded(engine_env):
    # Its credential needs are unknown, so it is parked to be safe (and an admin is alerted).
    engine_env.save(make_plan(), PlanState.SCHEDULED)
    _break_plan_json(engine_env.store, "plan-1")
    assert recover_after_restart(engine_env.store, engine_env.alerts) == ["plan-1"]
    assert engine_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS
    assert [(a.event, a.customer_id) for a in engine_env.sink.alerts] == [(AlertEvent.WAITING_FOR_CREDENTIALS, "?")]


# --- I6 / R42: an alert never depends on a successful store write ---------------------------------------

STORE_NOTE = "(Speichern im Zustandsspeicher fehlgeschlagen)"


def test_plan_finished_alert_goes_out_although_the_state_write_fails(engine_env):
    plan = make_plan(); engine_env.save(plan)
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("set_plan_state", when=lambda plan_id, state: state == PlanState.DONE)
    assert engine_env.engine_with(store=flaky).run(plan.plan_id) == PlanState.HALTED  # the error still halts
    assert flaky.failures == ["set_plan_state"]
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.PLAN_FINISHED, AlertEvent.PLAN_HALTED]
    assert engine_env.sink.alerts[1].message.endswith(STORE_NOTE)
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.HALTED


def test_waiting_alert_goes_out_although_the_event_write_fails(engine_env):
    plan = make_plan(); engine_env.save(plan); engine_env.vault.clear(plan.plan_id)
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("append_event")
    assert engine_env.engine_with(store=flaky).run(plan.plan_id) == PlanState.HALTED
    assert engine_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS, AlertEvent.PLAN_HALTED]
    assert engine_env.sink.alerts[0].message.endswith(STORE_NOTE)
    assert "OperationalError" in engine_env.sink.alerts[1].message


def test_halt_alert_goes_out_even_if_halting_cannot_be_stored(engine_env, caplog):
    plan = make_plan(); engine_env.save(plan)

    class NoStateWrites(FlakyStore):
        def set_plan_state(self, plan_id, state):
            raise sqlite3.OperationalError("disk I/O error")

        # Plan 2: state now written via transition_plan (R6)
        def transition_plan(self, plan_id, allowed_from, to):
            raise sqlite3.OperationalError("disk I/O error")

    with caplog.at_level(logging.ERROR, logger=engine_env.logger.name):
        assert engine_env.engine_with(store=NoStateWrites(engine_env.store)).run(plan.plan_id) == PlanState.HALTED
    assert engine_env.sink.events() == [AlertEvent.PLAN_STARTED, AlertEvent.PLAN_HALTED]
    assert all(a.message.endswith(STORE_NOTE) for a in engine_env.sink.alerts)
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.SCHEDULED
    assert caplog.records and all(r.exc_info is None for r in caplog.records)


# --- I7 / R43: errors before the first state write never leave a plan SCHEDULED silently -----------------


def test_load_error_halts_plan_with_alert(engine_env):
    plan = make_plan(); engine_env.save(plan)
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("load_plan", exc=KeyError("window"))
    assert engine_env.engine_with(store=flaky).run(plan.plan_id) == PlanState.HALTED
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.HALTED
    assert [(a.event, a.customer_id, a.plan_id) for a in engine_env.sink.alerts] == [
        (AlertEvent.PLAN_HALTED, "?", plan.plan_id)
    ]
    assert "KeyError" in engine_env.sink.alerts[0].message
    assert [e.kind for e in engine_env.store.events(plan.plan_id)] == ["plan_halted"]


def test_credential_check_error_halts_plan_with_alert(engine_env):
    plan = make_plan(); engine_env.save(plan)

    class BrokenVault(CredentialVault):
        def missing(self, plan_id, required):
            raise RuntimeError("Tresor kaputt")

    assert engine_env.engine_with(vault=BrokenVault()).run(plan.plan_id) == PlanState.HALTED
    assert engine_env.sink.events() == [AlertEvent.PLAN_HALTED]
    assert engine_env.sink.alerts[0].customer_id == "kunde-1"


def test_failing_refusal_check_returns_halted_without_writing_or_raising(engine_env, caplog):
    plan = make_plan(); engine_env.save(plan)
    flaky = FlakyStore(engine_env.store)
    flaky.fail_once("plan_state", exc=RuntimeError("db weg"))
    engine = engine_env.engine_with(store=flaky)
    with caplog.at_level(logging.ERROR, logger=engine_env.logger.name):
        assert engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.SCHEDULED  # nothing written
    assert engine_env.sink.alerts == [] and engine_env.store.events(plan.plan_id) == []
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)
    assert all(r.exc_info is None for r in caplog.records)
    # The in-memory run marker was released: the next run works.
    assert engine.run(plan.plan_id) == PlanState.DONE


# --- I5 / R41: event and step times come from the injected clock -----------------------------------------


def test_engine_events_and_step_times_use_the_injected_clock(engine_env):
    plan = make_plan(); engine_env.save(plan)
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    now = engine_env.clock.now()
    assert [e.at for e in engine_env.store.events(plan.plan_id)] == [now, now]
    rec = engine_env.store.step_record(plan.plan_id, "w1-vm1", StepName.VERIFY)
    assert rec.started_at == now and rec.finished_at == now


# --- Plan 2, Task 3: compare-and-set when entering RUNNING -----------------------------------------------


class _StaleStateStore(FlakyStore):
    """plan_state() answers SCHEDULED once (the engine's read), while an admin has already cancelled the plan."""

    def __init__(self, store) -> None:  # noqa: ANN001
        super().__init__(store)
        self.stale_reads = 1

    def plan_state(self, plan_id):  # noqa: ANN001, ANN201
        if self.stale_reads:
            self.stale_reads -= 1
            return PlanState.SCHEDULED
        return self._store.plan_state(plan_id)


def test_engine_does_not_start_a_plan_cancelled_meanwhile(engine_env, caplog):
    plan = make_plan(); engine_env.save(plan)  # with credentials: the run reaches _enter_running
    engine_env.store.set_plan_state(plan.plan_id, PlanState.CANCELLED)
    engine = engine_env.engine_with(store=_StaleStateStore(engine_env.store))
    with caplog.at_level(logging.WARNING, logger=engine_env.logger.name):
        assert engine.run(plan.plan_id) == PlanState.CANCELLED
    assert engine_env.sink.events() == []
    assert engine_env.vm_start_order() == []
    assert engine_env.store.started_at(plan.plan_id) is None
    assert engine_env.store.events(plan.plan_id) == []
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.CANCELLED
    assert engine_env.store.vm_states(plan.plan_id) == {}
    assert any(
        "hat seinen Zustand inzwischen geändert, Start entfällt" in r.getMessage() for r in caplog.records
    )
    assert all(r.exc_info is None for r in caplog.records)


def test_engine_does_not_park_a_plan_cancelled_meanwhile_when_credentials_are_missing(engine_env, caplog):
    plan = make_plan()
    engine_env.store.save_plan(plan, PlanState.SCHEDULED)  # no credentials in the vault (cancel cleared them)
    engine_env.store.set_plan_state(plan.plan_id, PlanState.CANCELLED)
    engine = engine_env.engine_with(store=_StaleStateStore(engine_env.store))
    with caplog.at_level(logging.WARNING, logger=engine_env.logger.name):
        assert engine.run(plan.plan_id) == PlanState.CANCELLED
    assert engine_env.sink.events() == []
    assert engine_env.store.events(plan.plan_id) == []
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.CANCELLED
    assert engine_env.vm_start_order() == []
    assert any("hat seinen Zustand inzwischen geändert" in r.getMessage() for r in caplog.records)
    assert all(r.exc_info is None for r in caplog.records)
