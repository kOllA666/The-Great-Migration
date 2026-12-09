import threading
from dataclasses import replace

import pytest
from fakes import HANG_LIMIT_S, FakeRollback, FakeStep, FlakyStore, HangingRollback, StubbornStep, fake_steps

from pmcore.models import FailurePolicy
from pmcore.states import StepName, StepStatus, VmState
from pmworker.alerts import AlertEvent
from pmworker.pipeline import run_vm
from pmworker.steps.base import PATH_A_ORDER, ProbeResult, StepOutcome


def test_all_ok_marks_every_step_done_and_vm_done(pipeline_env):
    r = pipeline_env.run(fake_steps())
    assert r.state == VmState.DONE
    assert all(pipeline_env.store.step_status("plan-1", "w1-vm1", s) == StepStatus.DONE for s in PATH_A_ORDER)

def test_rework_flag_yields_done_with_rework(pipeline_env):
    assert pipeline_env.run(fake_steps(FIRST_BOOT="rework")).state == VmState.DONE_WITH_REWORK

def test_failure_after_shutdown_rolls_back_new_vm_before_starting_source(pipeline_env):
    rb = FakeRollback()
    r = pipeline_env.run(fake_steps(VERIFY="fail"), rb, FailurePolicy.RESTART_SOURCE_AND_HALT)
    assert rb.calls == ["stop_and_detach_new", "start_source"]
    assert r.state == VmState.FAILED and r.failed_step == StepName.VERIFY
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED, AlertEvent.SOURCE_RESTARTED]

def test_failure_after_shutdown_with_halt_and_wait_does_not_touch_source(pipeline_env):
    rb = FakeRollback(); pipeline_env.run(fake_steps(TRANSFER="fail"), rb, FailurePolicy.HALT_AND_WAIT)
    assert rb.calls == []

def test_failure_before_shutdown_never_rolls_back(pipeline_env):
    rb = FakeRollback(); pipeline_env.run(fake_steps(GUEST_PREP="fail"), rb, FailurePolicy.RESTART_SOURCE_AND_HALT)
    assert rb.calls == []

def test_rollback_error_needs_admin(pipeline_env):
    r = pipeline_env.run(fake_steps(VERIFY="fail"), FakeRollback(fail=True), FailurePolicy.RESTART_SOURCE_AND_HALT)
    assert r.state == VmState.NEEDS_ADMIN

def test_hanging_step_times_out_and_cancels(pipeline_env):
    steps = fake_steps(TRANSFER="hang"); steps[3].timeout_s = 0.2
    pipeline_env.run(steps)
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.TIMED_OUT
    assert pipeline_env.ctx.cancel.is_set() and AlertEvent.STEP_TIMEOUT in [a.event for a in pipeline_env.sink.alerts]

@pytest.mark.parametrize("probe, expected_runs, expected_state", [
    (ProbeResult.DONE, 0, VmState.DONE), (ProbeResult.NOT_DONE, 1, VmState.DONE), (ProbeResult.UNKNOWN, 0, VmState.NEEDS_ADMIN)])
def test_resume_probes_step_left_running(pipeline_env, probe, expected_runs, expected_state):
    for s in PATH_A_ORDER[:3]:
        pipeline_env.store.set_step("plan-1", "w1-vm1", s, StepStatus.DONE)
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    steps = fake_steps(); steps[3].probe_result = probe
    rb = FakeRollback()
    r = run_vm(pipeline_env.ctx, steps, pipeline_env.store, rb, FailurePolicy.RESTART_SOURCE_AND_HALT, pipeline_env.alerts, "kunde-1")
    assert steps[3].runs == expected_runs and r.state == expected_state and rb.calls == []
    assert steps[0].runs == 0  # erledigte Schritte werden nicht wiederholt


# --- additional tests ---------------------------------------------------------------------

ALL_RESTART = FailurePolicy.RESTART_SOURCE_AND_HALT


def _hang_steps(name: str, timeout_s: float = 0.1) -> list[FakeStep]:
    steps = fake_steps(**{name: "hang"})
    for step in steps:
        if step.name.name == name:
            step.timeout_s = timeout_s
    return steps


def _step_details(env) -> list[str]:
    # The store has no public getter for the step detail, so read the column directly.
    return [row[0] for row in env.store._conn.execute("SELECT detail FROM steps")]


def test_timeout_alert_order_and_status_stays_timed_out(pipeline_env):
    r = pipeline_env.run(_hang_steps("TRANSFER"))
    assert pipeline_env.sink.events() == [AlertEvent.STEP_TIMEOUT, AlertEvent.VM_FAILED]
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.TIMED_OUT
    assert r.state == VmState.FAILED and r.failed_step == StepName.TRANSFER
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.FAILED


def test_timeout_after_shutdown_rolls_back_and_alerts_in_order(pipeline_env):
    rb = FakeRollback()
    pipeline_env.run(_hang_steps("TRANSFER"), rb, ALL_RESTART)
    assert rb.calls == ["stop_and_detach_new", "start_source"]
    assert pipeline_env.sink.events() == [
        AlertEvent.STEP_TIMEOUT,
        AlertEvent.VM_FAILED,
        AlertEvent.SOURCE_RESTARTED,
    ]
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.TIMED_OUT


def test_shutdown_source_timeout_does_not_roll_back(pipeline_env):
    rb = FakeRollback()
    pipeline_env.run(_hang_steps("SHUTDOWN_SOURCE"), rb, ALL_RESTART)
    assert rb.calls == []
    assert pipeline_env.sink.events() == [AlertEvent.STEP_TIMEOUT, AlertEvent.VM_FAILED]


def test_shutdown_source_failure_does_not_roll_back(pipeline_env):
    rb = FakeRollback()
    r = pipeline_env.run(fake_steps(SHUTDOWN_SOURCE="fail"), rb, ALL_RESTART)
    assert rb.calls == [] and r.state == VmState.FAILED
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.SHUTDOWN_SOURCE) == StepStatus.FAILED


def test_rollback_runs_even_if_create_vm_never_ran(pipeline_env):
    rb = FakeRollback()
    steps = fake_steps(TRANSFER="fail")
    pipeline_env.run(steps, rb, ALL_RESTART)
    assert rb.calls == ["stop_and_detach_new", "start_source"]
    assert steps[4].runs == 0  # CREATE_VM was never reached


def test_successful_rollback_stores_source_restarted_event(pipeline_env):
    pipeline_env.run(fake_steps(VERIFY="fail"), FakeRollback(), ALL_RESTART)
    assert [e.kind for e in pipeline_env.store.events("plan-1")] == ["source_restarted"]


def test_rollback_failure_sends_second_vm_failed_with_hint(pipeline_env):
    # R38 (replaces R17 here): VM_FAILED goes out before the rollback, a second one reports the rollback failure.
    rb = FakeRollback(fail=True)
    r = pipeline_env.run(fake_steps(VERIFY="fail"), rb, ALL_RESTART)
    assert rb.calls == ["stop_and_detach_new"]  # the first failing call ends the rollback
    assert r.state == VmState.NEEDS_ADMIN and r.failed_step == StepName.VERIFY
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED, AlertEvent.VM_FAILED]
    assert "Rücksetzen läuft" in pipeline_env.sink.alerts[0].message
    assert "Rücksetzen fehlgeschlagen" in pipeline_env.sink.alerts[1].message
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.NEEDS_ADMIN
    assert [e.kind for e in pipeline_env.store.events("plan-1")] == ["rollback_failed"]


def test_probe_unknown_leaves_step_running_and_alerts_once(pipeline_env):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    steps = fake_steps(); steps[0].probe_result = ProbeResult.UNKNOWN
    rb = FakeRollback()
    r = pipeline_env.run(steps, rb, ALL_RESTART)
    assert r.state == VmState.NEEDS_ADMIN and r.failed_step == StepName.PRECHECK
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.PRECHECK) == StepStatus.RUNNING
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]
    assert steps[0].runs == 0 and steps[1].runs == 0 and rb.calls == []
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.NEEDS_ADMIN


def test_probe_raising_needs_admin_without_run_or_rollback(pipeline_env):
    class BrokenProbe(FakeStep):
        def probe(self, ctx):
            raise RuntimeError("probe kaputt")

    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    steps = fake_steps(); steps[0] = BrokenProbe(StepName.PRECHECK)
    rb = FakeRollback()
    r = pipeline_env.run(steps, rb, ALL_RESTART)
    assert r.state == VmState.NEEDS_ADMIN and steps[0].runs == 0 and rb.calls == []
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.PRECHECK) == StepStatus.RUNNING
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]
    assert "probe kaputt" in pipeline_env.sink.alerts[0].message


def test_done_step_is_skipped_without_probe_or_run(pipeline_env):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.DONE)
    steps = fake_steps()
    pipeline_env.run(steps)
    assert steps[0].runs == 0 and steps[0].probes == 0 and steps[1].runs == 1


def test_raising_step_is_failed_and_stops_pipeline(pipeline_env):
    steps = fake_steps(GUEST_PREP="raise")
    r = pipeline_env.run(steps)
    assert r.state == VmState.FAILED and r.failed_step == StepName.GUEST_PREP
    assert "RuntimeError" in r.message
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.GUEST_PREP) == StepStatus.FAILED
    assert steps[2].runs == 0  # later steps never start
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]


def test_alerts_carry_identity_fields(pipeline_env):
    pipeline_env.run(_hang_steps("TRANSFER"), FakeRollback(), ALL_RESTART)
    assert len(pipeline_env.sink.alerts) == 3
    for a in pipeline_env.sink.alerts:
        assert (a.customer_id, a.plan_id, a.vm_key, a.step) == (
            "kunde-1", "plan-1", "w1-vm1", StepName.TRANSFER)


def test_cancel_set_before_step_fails_it_as_aborted(pipeline_env):
    pipeline_env.ctx.cancel.set()
    steps = fake_steps()
    r = pipeline_env.run(steps)
    assert r.state == VmState.FAILED and r.failed_step == StepName.PRECHECK
    assert "abgebrochen" in r.message
    assert all(s.runs == 0 for s in steps)
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.PRECHECK) == StepStatus.FAILED


def test_vm_state_is_running_during_steps_and_final_state_persisted(pipeline_env):
    seen: list[VmState] = []

    class Spy(FakeStep):
        def run(self, ctx):
            seen.append(pipeline_env.store.vm_state("plan-1", "w1-vm1"))
            return super().run(ctx)

    steps = fake_steps(); steps[0] = Spy(StepName.PRECHECK)
    r = pipeline_env.run(steps)
    assert seen == [VmState.RUNNING]
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == r.state == VmState.DONE


def test_rework_state_is_persisted(pipeline_env):
    pipeline_env.run(fake_steps(FIRST_BOOT="rework"))
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.DONE_WITH_REWORK


@pytest.mark.parametrize("behavior", ["fail", "raise"])
def test_secret_in_step_output_never_reaches_store_or_alerts(pipeline_env, behavior):
    secret = pipeline_env.vault.get("plan-1", "pve_token").reveal()
    steps = fake_steps(TRANSFER=behavior)
    steps[3].log_text = f"Anmeldung mit {secret} abgelehnt"
    pipeline_env.run(steps, FakeRollback(), ALL_RESTART)
    details = _step_details(pipeline_env)
    assert any("abgelehnt" in d for d in details)  # the text was stored, just redacted
    assert not any(secret in d for d in details)
    assert not any(secret in a.message for a in pipeline_env.sink.alerts)
    assert not any(secret in e.message for e in pipeline_env.store.events("plan-1"))


def test_secret_in_rollback_error_never_reaches_alerts(pipeline_env):
    secret = pipeline_env.vault.get("plan-1", "pve_token").reveal()

    class LeakyRollback(FakeRollback):
        def stop_and_detach_new(self, ctx):
            raise RuntimeError(f"API-Token {secret} ungültig")

    r = pipeline_env.run(fake_steps(VERIFY="fail"), LeakyRollback(), ALL_RESTART)
    assert r.state == VmState.NEEDS_ADMIN
    assert not any(secret in a.message for a in pipeline_env.sink.alerts)
    assert "***" in pipeline_env.sink.alerts[1].message  # R38: the rollback error is in the second VM_FAILED
    assert not any(secret in e.message for e in pipeline_env.store.events("plan-1"))


# --- R18-R20: rollback context, probe timeout, TIMED_OUT resume --------------------------------


def test_rollback_gets_fresh_cancel_even_after_timeout(pipeline_env):
    seen: list[bool] = []

    class CancelRecordingRollback:
        def stop_and_detach_new(self, ctx):
            seen.append(ctx.cancel.is_set())

        def start_source(self, ctx):
            seen.append(ctx.cancel.is_set())

    rb = CancelRecordingRollback()
    pipeline_env.run(_hang_steps("TRANSFER"), rb, ALL_RESTART)
    assert pipeline_env.ctx.cancel.is_set()  # the step context is cancelled ...
    assert seen == [False, False]  # ... the rollback context is not


def test_rollback_context_is_same_vm_and_shared(pipeline_env):
    got = []

    class Recording:
        def stop_and_detach_new(self, ctx):
            got.append(ctx)

        def start_source(self, ctx):
            got.append(ctx)

    pipeline_env.run(fake_steps(VERIFY="fail"), Recording(), ALL_RESTART)
    assert all(c.vm is pipeline_env.ctx.vm and c.shared is pipeline_env.ctx.shared for c in got)


class HangingProbe(FakeStep):
    def probe(self, ctx):
        self.probes += 1
        # Released by the pipeline via ctx.cancel on timeout; bounded so a regression fails instead of hanging (I8).
        if not ctx.cancel.wait(HANG_LIMIT_S):
            raise AssertionError("cancel wurde nie gesetzt")
        return ProbeResult.DONE


def test_hanging_probe_times_out_as_unknown(pipeline_env):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    steps = fake_steps(); steps[0] = HangingProbe(StepName.PRECHECK, timeout_s=0.2)
    rb = FakeRollback()
    r = pipeline_env.run(steps, rb, ALL_RESTART)
    assert r.state == VmState.NEEDS_ADMIN and r.failed_step == StepName.PRECHECK
    assert steps[0].runs == 0 and steps[1].runs == 0 and rb.calls == []
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.PRECHECK) == StepStatus.RUNNING
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]
    assert pipeline_env.ctx.cancel.is_set()
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.NEEDS_ADMIN


@pytest.mark.parametrize("probe, expected_runs, expected_state", [
    (ProbeResult.DONE, 0, VmState.DONE),
    (ProbeResult.NOT_DONE, 1, VmState.DONE),
    (ProbeResult.UNKNOWN, 0, VmState.NEEDS_ADMIN)])
def test_resume_probes_step_left_timed_out(pipeline_env, probe, expected_runs, expected_state):
    for s in PATH_A_ORDER[:3]:
        pipeline_env.store.set_step("plan-1", "w1-vm1", s, StepStatus.DONE)
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.TIMED_OUT)
    steps = fake_steps(); steps[3].probe_result = probe
    rb = FakeRollback()
    r = pipeline_env.run(steps, rb, ALL_RESTART)
    assert steps[3].probes == 1 and steps[3].runs == expected_runs
    assert r.state == expected_state and rb.calls == []
    if probe == ProbeResult.UNKNOWN:  # status is left as stored for the admin
        assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.TIMED_OUT


@pytest.mark.parametrize("status", [StepStatus.FAILED, StepStatus.PENDING])
def test_resume_reruns_failed_or_pending_step_without_probe(pipeline_env, status):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, status)
    steps = fake_steps()
    r = pipeline_env.run(steps)
    assert steps[0].probes == 0 and steps[0].runs == 1 and r.state == VmState.DONE


def test_vm_is_needs_admin_while_rollback_runs_and_failed_after_success(pipeline_env):
    # R28a: a crash during rollback must leave NEEDS_ADMIN behind, never FAILED with the source VM still off.
    seen = []
    store = pipeline_env.store

    class SpyRollback:
        def stop_and_detach_new(self, ctx):
            seen.append(("stop_and_detach_new", store.vm_state("plan-1", "w1-vm1")))

        def start_source(self, ctx):
            seen.append(("start_source", store.vm_state("plan-1", "w1-vm1")))

    r = pipeline_env.run(fake_steps(VERIFY="fail"), SpyRollback(), ALL_RESTART)
    assert seen == [("stop_and_detach_new", VmState.NEEDS_ADMIN), ("start_source", VmState.NEEDS_ADMIN)]
    assert r.state == VmState.FAILED and store.vm_state("plan-1", "w1-vm1") == VmState.FAILED


# --- C1 / R37: a step thread that ignores cancel blocks the rollback ---------------------------------


UNRESPONSIVE_HINT = "Schritt-Thread reagiert nicht – Quelle wurde nicht gestartet"


def _run_stubborn(env, stubborn, rollback, policy=ALL_RESTART, **kwargs):
    steps = fake_steps()
    steps[PATH_A_ORDER.index(stubborn.name)] = stubborn
    try:
        return env.run(steps, rollback, policy, **kwargs)
    finally:
        stubborn.release.set()
        assert stubborn.finished.wait(10)


def test_unresponsive_step_thread_needs_admin_without_rollback(pipeline_env):
    stubborn = StubbornStep(StepName.FIRST_BOOT, timeout_s=0.2)
    rb = FakeRollback()
    r = _run_stubborn(pipeline_env, stubborn, rb)
    assert rb.calls == []  # the source is never started while the abandoned thread may still act
    assert r.state == VmState.NEEDS_ADMIN and r.failed_step == StepName.FIRST_BOOT
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.NEEDS_ADMIN
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.FIRST_BOOT) == StepStatus.TIMED_OUT
    assert pipeline_env.sink.events() == [AlertEvent.STEP_TIMEOUT, AlertEvent.VM_FAILED]
    assert UNRESPONSIVE_HINT in pipeline_env.sink.alerts[1].message
    assert [e.kind for e in pipeline_env.store.events("plan-1")] == ["step_thread_unresponsive"]


def test_unresponsive_step_thread_without_due_rollback_still_needs_admin(pipeline_env):
    # The abandoned thread may still act on the VM, so the VM needs an admin even if no rollback was due.
    stubborn = StubbornStep(StepName.TRANSFER, timeout_s=0.2)
    rb = FakeRollback()
    r = _run_stubborn(pipeline_env, stubborn, rb, FailurePolicy.HALT_AND_WAIT)
    assert rb.calls == [] and r.state == VmState.NEEDS_ADMIN
    assert pipeline_env.sink.events() == [AlertEvent.STEP_TIMEOUT, AlertEvent.VM_FAILED]
    assert "Schritt-Thread reagiert nicht" in pipeline_env.sink.alerts[1].message
    assert [e.kind for e in pipeline_env.store.events("plan-1")] == ["step_thread_unresponsive"]


def test_step_thread_ending_within_the_grace_wait_gets_the_normal_rollback(pipeline_env):
    # FakeStep "hang" returns as soon as cancel is set: the bounded post-wait sees it finish.
    rb = FakeRollback()
    r = pipeline_env.run(_hang_steps("FIRST_BOOT", timeout_s=0.2), rb, ALL_RESTART)
    assert rb.calls == ["stop_and_detach_new", "start_source"] and r.state == VmState.FAILED
    assert "step_thread_unresponsive" not in [e.kind for e in pipeline_env.store.events("plan-1")]


def test_unresponsive_probe_thread_needs_admin_with_event(pipeline_env):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    stubborn = StubbornStep(StepName.PRECHECK, timeout_s=0.2, where="probe")
    rb = FakeRollback()
    r = _run_stubborn(pipeline_env, stubborn, rb)
    assert r.state == VmState.NEEDS_ADMIN and stubborn.runs == 0 and rb.calls == []
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]
    assert "Schritt-Thread reagiert nicht" in pipeline_env.sink.alerts[0].message
    assert [e.kind for e in pipeline_env.store.events("plan-1")] == ["step_thread_unresponsive"]


def test_grace_wait_formula():
    from pmworker.pipeline import _grace_s

    assert _grace_s(0.1) == 0.05 and _grace_s(1.0) == 0.1 and _grace_s(60.0) == 6.0 and _grace_s(3600.0) == 30.0


# --- I2 / R38: rollback with time limit, VM_FAILED before the rollback --------------------------------


def test_vm_failed_is_sent_before_the_rollback_starts(pipeline_env):
    seen = []
    sink = pipeline_env.sink

    class SpyRollback:
        def stop_and_detach_new(self, ctx):
            seen.append(list(sink.events()))

        def start_source(self, ctx):
            seen.append(list(sink.events()))

    pipeline_env.run(fake_steps(VERIFY="fail"), SpyRollback(), ALL_RESTART)
    assert seen == [[AlertEvent.VM_FAILED], [AlertEvent.VM_FAILED]]
    assert "VERIFY: fehlgeschlagen" in sink.alerts[0].message and "Rücksetzen läuft" in sink.alerts[0].message
    assert sink.events() == [AlertEvent.VM_FAILED, AlertEvent.SOURCE_RESTARTED]


def test_vm_failed_without_rollback_does_not_announce_one(pipeline_env):
    pipeline_env.run(fake_steps(VERIFY="fail"), FakeRollback(), FailurePolicy.HALT_AND_WAIT)
    assert "Rücksetzen" not in pipeline_env.sink.alerts[0].message


def test_hanging_stop_and_detach_never_starts_the_source(pipeline_env):
    rb = HangingRollback("stop_and_detach_new")
    try:
        r = pipeline_env.run(fake_steps(VERIFY="fail"), rb, ALL_RESTART, rollback_timeout_s=0.2)
    finally:
        rb.release.set()
        assert rb.finished.wait(10)
    assert rb.calls == ["stop_and_detach_new"]  # spec 7.4: never start the source before the new VM is stopped
    assert r.state == VmState.NEEDS_ADMIN
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.NEEDS_ADMIN
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED, AlertEvent.VM_FAILED]
    assert "Rücksetzen hängt" in pipeline_env.sink.alerts[1].message
    assert [e.kind for e in pipeline_env.store.events("plan-1")] == ["rollback_failed"]


def test_hanging_start_source_needs_admin_without_source_restarted(pipeline_env):
    rb = HangingRollback("start_source")
    try:
        r = pipeline_env.run(fake_steps(VERIFY="fail"), rb, ALL_RESTART, rollback_timeout_s=0.2)
    finally:
        rb.release.set()
        assert rb.finished.wait(10)
    assert rb.calls == ["stop_and_detach_new", "start_source"] and r.state == VmState.NEEDS_ADMIN
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED, AlertEvent.VM_FAILED]
    assert "Rücksetzen hängt" in pipeline_env.sink.alerts[1].message


def test_each_rollback_action_gets_its_own_fresh_cancel(pipeline_env):
    got = []

    class Recording:
        def stop_and_detach_new(self, ctx):
            got.append(ctx.cancel)

        def start_source(self, ctx):
            got.append(ctx.cancel)

    pipeline_env.run(fake_steps(VERIFY="fail"), Recording(), ALL_RESTART)
    assert len(got) == 2 and got[0] is not got[1] and not any(c.is_set() for c in got)
    assert all(c is not pipeline_env.ctx.cancel for c in got)


# --- I6 / R42: pipeline alerts do not depend on store writes -------------------------------------------


def test_vm_failed_goes_out_although_the_state_write_fails(pipeline_env):
    flaky = FlakyStore(pipeline_env.store)
    flaky.fail_once("set_vm_state", when=lambda plan_id, vm_key, state: state == VmState.FAILED)
    with pytest.raises(Exception, match="database is locked"):  # existing handling: the engine's _run_one
        run_vm(pipeline_env.ctx, fake_steps(VERIFY="fail"), flaky, FakeRollback(), FailurePolicy.HALT_AND_WAIT,
               pipeline_env.alerts, "kunde-1")
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]
    assert pipeline_env.sink.alerts[0].message.endswith("(Speichern im Zustandsspeicher fehlgeschlagen)")


def test_probe_unknown_alert_goes_out_although_the_event_write_fails(pipeline_env):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    steps = fake_steps(); steps[0].probe_result = ProbeResult.UNKNOWN
    flaky = FlakyStore(pipeline_env.store)
    flaky.fail_once("append_event")
    with pytest.raises(Exception, match="database is locked"):
        run_vm(pipeline_env.ctx, steps, flaky, FakeRollback(), ALL_RESTART, pipeline_env.alerts, "kunde-1")
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED]
    assert pipeline_env.sink.alerts[0].message.endswith("(Speichern im Zustandsspeicher fehlgeschlagen)")
    assert pipeline_env.store.vm_state("plan-1", "w1-vm1") == VmState.NEEDS_ADMIN


# --- I5 / R41: durable rework flag, step data and timestamps -------------------------------------------


class DataStep(FakeStep):
    """Returns ``data`` with its outcome and records the ctx.shared it saw."""

    def __init__(self, name, data=None, rework=False):
        super().__init__(name)
        self.data = data or {}
        self.rework = rework
        self.seen_shared: list[dict] = []

    def run(self, ctx):
        self.runs += 1
        self.seen_shared.append(dict(ctx.shared))
        return StepOutcome(ok=True, needs_rework=self.rework, data=self.data)


def _fresh_ctx(env):
    # After a crash nothing survives in RAM: new shared dict, new cancel event.
    return replace(env.ctx, shared={}, cancel=threading.Event())


def _resume(env, steps, ctx=None):
    return run_vm(ctx or _fresh_ctx(env), steps, env.store, FakeRollback(), ALL_RESTART, env.alerts, "kunde-1")


def test_rework_flag_survives_a_crash_and_resume(pipeline_env):
    # Probe A: FIRST_BOOT=rework, crash in VERIFY, resume must end DONE_WITH_REWORK.
    first = fake_steps(FIRST_BOOT="rework")
    pipeline_env.run(first[:7])
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.VERIFY, StepStatus.RUNNING)
    again = fake_steps()
    r = _resume(pipeline_env, again)
    assert again[6].runs == 0 and again[7].probes == 1 and again[7].runs == 1
    assert r.state == VmState.DONE_WITH_REWORK
    assert pipeline_env.store.step_record("plan-1", "w1-vm1", StepName.FIRST_BOOT).needs_rework is True


def test_step_data_is_stored_and_rebuilt_into_shared_on_resume(pipeline_env):
    ip = {"nic0": {"ip": "10.0.0.5/24", "gw": "10.0.0.1", "mac": "00:11:22:33:44:55"}}
    first = fake_steps()
    first[1] = DataStep(StepName.GUEST_PREP, {"ip_config": ip, "os": "windows"})
    first[4] = DataStep(StepName.CREATE_VM, {"os": "windows-2022"})  # later steps win (update in path order)
    pipeline_env.run(first[:5])
    assert pipeline_env.ctx.shared == {"ip_config": ip, "os": "windows-2022"}  # normal run merges data too
    assert pipeline_env.store.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP).data == {
        "ip_config": ip, "os": "windows",
    }
    again = fake_steps()
    again[6] = DataStep(StepName.FIRST_BOOT)
    ctx = _fresh_ctx(pipeline_env)
    assert _resume(pipeline_env, again, ctx).state == VmState.DONE
    assert again[6].seen_shared == [{"ip_config": ip, "os": "windows-2022"}]
    assert again[1].runs == 0


def test_secret_in_step_data_is_redacted_in_the_store(pipeline_env):
    secret = pipeline_env.vault.get("plan-1", "pve_token").reveal()
    steps = fake_steps()
    steps[1] = DataStep(StepName.GUEST_PREP, {"note": f"token {secret}"})
    pipeline_env.run(steps)
    assert pipeline_env.store.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP).data == {"note": "token ***"}
    raw = [row[0] for row in pipeline_env.store._conn.execute("SELECT data_json FROM steps")]
    assert not any(secret in r for r in raw)


def test_probe_done_uses_the_stored_record_and_without_one_has_no_rework(pipeline_env):
    store = pipeline_env.store
    for s in PATH_A_ORDER[:6]:
        store.set_step("plan-1", "w1-vm1", s, StepStatus.DONE)
    store.set_step("plan-1", "w1-vm1", StepName.FIRST_BOOT, StepStatus.RUNNING)
    steps = fake_steps(FIRST_BOOT="rework"); steps[6].probe_result = ProbeResult.DONE
    r = _resume(pipeline_env, steps)
    assert steps[6].runs == 0 and r.state == VmState.DONE  # no stored record: no rework, no data


def test_probe_done_keeps_rework_and_data_of_the_stored_record(pipeline_env):
    store = pipeline_env.store
    for s in PATH_A_ORDER[:6]:
        store.set_step("plan-1", "w1-vm1", s, StepStatus.DONE)
    store.set_step("plan-1", "w1-vm1", StepName.FIRST_BOOT, StepStatus.TIMED_OUT, needs_rework=True, data={"x": 1})
    steps = fake_steps(); steps[6].probe_result = ProbeResult.DONE
    steps[7] = DataStep(StepName.VERIFY)
    r = _resume(pipeline_env, steps)
    assert r.state == VmState.DONE_WITH_REWORK and steps[7].seen_shared == [{"x": 1}]
    assert store.step_record("plan-1", "w1-vm1", StepName.FIRST_BOOT).status == StepStatus.DONE


def test_pipeline_steps_get_start_and_finish_times(pipeline_env):
    pipeline_env.run(fake_steps(TRANSFER="fail"))
    done = pipeline_env.store.step_record("plan-1", "w1-vm1", StepName.PRECHECK)
    failed = pipeline_env.store.step_record("plan-1", "w1-vm1", StepName.TRANSFER)
    for rec in (done, failed):
        assert rec.started_at is not None and rec.finished_at is not None and rec.started_at <= rec.finished_at
    assert pipeline_env.store.step_record("plan-1", "w1-vm1", StepName.CREATE_VM).started_at is None


def test_probe_unknown_writes_a_store_event(pipeline_env):
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    steps = fake_steps(); steps[0].probe_result = ProbeResult.UNKNOWN
    pipeline_env.run(steps, FakeRollback(), ALL_RESTART)
    events = pipeline_env.store.events("plan-1")
    assert [e.kind for e in events] == ["probe_unknown"] and "unklar" in events[0].message
