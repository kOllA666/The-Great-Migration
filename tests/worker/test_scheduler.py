import logging
from dataclasses import replace

import pytest
from fakes import FlakyStore, make_plan

from pmcore.states import PlanState
from pmworker.alerts import AlertEvent
from pmworker.engine import recover_after_restart
from pmworker.scheduler import Scheduler


def test_scheduled_plan_starts_at_window_start(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T21:59"); assert sched_env.tick() == {} and sched_env.started == []
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick(); assert sched_env.started == ["plan-1"]

def test_start_within_grace_still_starts(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:15"); sched_env.tick(); assert sched_env.started == ["plan-1"]

def test_start_after_grace_is_missed_and_never_started_late(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:16")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    assert sched_env.started == [] and sched_env.sink.events() == [AlertEvent.START_MISSED]

def test_missing_credentials_at_start_waits_then_starts_when_entered_in_grace(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-09T22:00"); assert sched_env.tick() == {"plan-1": PlanState.WAITING_FOR_CREDENTIALS}
    sched_env.tick(); assert sched_env.sink.events().count(AlertEvent.WAITING_FOR_CREDENTIALS) == 1
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-09T22:10"); sched_env.tick()
    assert sched_env.started == ["plan-1"]

def test_credentials_entered_after_grace_means_missed(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-09T22:30")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED} and sched_env.started == []

def test_resumed_plan_continues_only_inside_window(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    sched_env.clock.set_local("2027-01-10T04:00"); sched_env.tick(); assert sched_env.started == ["plan-1"]

def test_resumed_plan_after_window_end_pauses(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    sched_env.clock.set_local("2027-01-10T05:00")
    assert sched_env.tick() == {"plan-1": PlanState.PAUSED_WINDOW_END} and sched_env.started == []

def test_start_on_dst_end_night_uses_first_occurrence(sched_env):
    sched_env.save(make_plan(window_start="2027-10-31T02:30", window_end="2027-10-31T05:00"), PlanState.SCHEDULED)
    sched_env.clock.set_utc("2027-10-31T00:30"); sched_env.tick(); assert sched_env.started == ["plan-1"]


# -- additional tests (controller rulings R30-R33) ------------------------------------


def test_repeated_ticks_hand_over_an_unchanged_plan_only_once(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:00")
    assert sched_env.tick() == {}
    sched_env.tick(); sched_env.tick()
    sched_env.clock.set_local("2027-01-09T22:10"); sched_env.tick()
    assert sched_env.started == ["plan-1"]


def test_hand_off_is_repeated_after_the_stored_state_changed(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    sched_env.store.set_plan_state("plan-1", PlanState.WAITING_FOR_CREDENTIALS)  # engine parked it
    sched_env.tick(); sched_env.tick()
    assert sched_env.started == ["plan-1", "plan-1"]


def test_hand_off_memory_is_dropped_once_the_plan_left_the_scheduler_states(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    sched_env.store.set_plan_state("plan-1", PlanState.RUNNING)
    sched_env.tick()
    assert sched_env.started == ["plan-1"]
    sched_env.store.set_plan_state("plan-1", PlanState.SCHEDULED)  # e.g. rescheduled by an admin
    sched_env.tick()
    assert sched_env.started == ["plan-1", "plan-1"]


def test_grace_boundary_is_inclusive_and_one_second_later_is_missed(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)  # 21:00 UTC
    sched_env.clock.set_utc("2027-01-09T21:15:00")
    assert sched_env.tick() == {} and sched_env.started == ["plan-1"]
    assert sched_env.store.plan_state("plan-1") == PlanState.SCHEDULED

    sched_env.save(replace(make_plan(window_start="2027-01-09T22:00"), plan_id="plan-2"), PlanState.SCHEDULED)
    # The engine took plan-1 over. A hand-off still SCHEDULED after the grace would be START_MISSED (R43).
    sched_env.store.set_plan_state("plan-1", PlanState.RUNNING)
    sched_env.clock.set_utc("2027-01-09T21:15:01")
    assert sched_env.tick() == {"plan-2": PlanState.START_MISSED}
    assert sched_env.started == ["plan-1"]


def test_start_exactly_at_window_start_second_precision(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_utc("2027-01-09T20:59:59")
    sched_env.tick(); assert sched_env.started == []
    sched_env.clock.set_utc("2027-01-09T21:00:00")
    sched_env.tick(); assert sched_env.started == ["plan-1"]


def test_scheduled_plan_without_window_starts_immediately(sched_env):
    sched_env.save(make_plan(), PlanState.SCHEDULED)
    assert make_plan().window is None
    assert sched_env.tick() == {} and sched_env.started == ["plan-1"]
    assert sched_env.sink.alerts == []


def test_scheduled_plan_without_window_and_credentials_waits_then_starts(sched_env):
    sched_env.save(make_plan(), PlanState.SCHEDULED); sched_env.vault.clear("plan-1")
    assert sched_env.tick() == {"plan-1": PlanState.WAITING_FOR_CREDENTIALS}
    assert sched_env.started == []
    sched_env.tick()
    assert sched_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS]
    sched_env.fill_credentials("plan-1")
    assert sched_env.tick() == {} and sched_env.started == ["plan-1"]


def test_no_window_means_start_is_never_missed(sched_env):
    sched_env.save(make_plan(), PlanState.SCHEDULED)
    sched_env.clock.set_local("2030-01-01T00:00")
    sched_env.tick()
    assert sched_env.started == ["plan-1"] and AlertEvent.START_MISSED not in sched_env.sink.events()


def test_state_changes_write_events_and_alerts_with_ids_and_german_messages(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.save(replace(make_plan(window_start="2027-01-09T22:00"), plan_id="plan-2"), PlanState.SCHEDULED)
    sched_env.vault.clear("plan-2")
    sched_env.clock.set_local("2027-01-09T22:16")
    sched_env.tick()
    missed = [a for a in sched_env.sink.alerts if a.event == AlertEvent.START_MISSED]
    assert {a.plan_id for a in missed} == {"plan-1", "plan-2"}
    assert all(a.customer_id == "kunde-1" for a in missed)
    assert missed[0].message == (
        "Startzeit verpasst (Toleranz 15 min überschritten) – Plan wird nicht verspätet gestartet"
    )
    events = sched_env.store.events("plan-1")
    assert [e.kind for e in events] == ["start_missed"] and events[0].message == missed[0].message

    sched_env.save(replace(make_plan(window_start="2027-01-10T22:00"), plan_id="plan-3"), PlanState.SCHEDULED)
    sched_env.vault.clear("plan-3")
    sched_env.clock.set_local("2027-01-10T22:00"); sched_env.tick()
    waiting = [a for a in sched_env.sink.alerts if a.event == AlertEvent.WAITING_FOR_CREDENTIALS]
    assert len(waiting) == 1 and waiting[0].plan_id == "plan-3" and waiting[0].customer_id == "kunde-1"
    assert "pve_token" in waiting[0].message
    assert [e.kind for e in sched_env.store.events("plan-3")] == ["waiting_for_credentials"]


def test_resumed_plan_pausing_at_window_end_alerts_and_logs(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    sched_env.clock.set_local("2027-01-10T05:30")
    sched_env.tick(); sched_env.tick()
    assert sched_env.sink.events() == [AlertEvent.PLAN_HALTED]
    alert = sched_env.sink.alerts[0]
    assert (alert.customer_id, alert.plan_id) == ("kunde-1", "plan-1")
    assert [e.kind for e in sched_env.store.events("plan-1")] == ["plan_paused_window_end"]
    assert sched_env.store.plan_state("plan-1") == PlanState.PAUSED_WINDOW_END


def test_resumed_plan_without_window_starts(sched_env):
    sched_env.save(make_plan(), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    assert sched_env.tick() == {} and sched_env.started == ["plan-1"]


def test_resumed_plan_with_missing_credentials_does_nothing_and_stays_silent(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.vault.clear("plan-1")
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    for local in ("2027-01-10T04:00", "2027-01-10T06:00"):  # inside and after the window
        sched_env.clock.set_local(local)
        assert sched_env.tick() == {}
    assert sched_env.started == [] and sched_env.sink.alerts == []
    assert sched_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS


@pytest.mark.parametrize(
    "state",
    [
        PlanState.DRAFT,
        PlanState.RUNNING,
        PlanState.HALTED,
        PlanState.PAUSED_WINDOW_END,
        PlanState.START_MISSED,
        PlanState.DONE,
        PlanState.CANCELLED,
    ],
)
def test_other_states_are_ignored(sched_env, state):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), state)
    for local in ("2027-01-09T22:05", "2027-01-09T23:00", "2027-01-10T06:00"):
        sched_env.clock.set_local(local)
        assert sched_env.tick() == {}
    assert sched_env.started == [] and sched_env.sink.alerts == []
    assert sched_env.store.plan_state("plan-1") == state
    assert sched_env.store.events("plan-1") == []


def test_one_failing_start_does_not_block_other_plans(sched_env, caplog):
    secret = "pve-token-s3cr3t-value"
    sched_env.save(make_plan(), PlanState.SCHEDULED)
    sched_env.save(replace(make_plan(), plan_id="plan-2"), PlanState.SCHEDULED)
    sched_env.vault.put("plan-2", "pve_token", secret, "test")
    sched_env.start_errors["plan-1"] = RuntimeError(f"boom {secret}")
    with caplog.at_level(logging.ERROR, logger="pmworker.scheduler"):
        assert sched_env.tick() == {}
    assert sched_env.started == ["plan-2"]
    assert sched_env.store.plan_state("plan-1") == PlanState.SCHEDULED
    records = [r for r in caplog.records if r.name == "pmworker.scheduler"]
    assert len(records) == 1 and records[0].exc_info is None
    assert "RuntimeError" in records[0].getMessage() and "plan-1" in records[0].getMessage()
    assert secret not in caplog.text and "***" in records[0].getMessage()

    # No hand-off was recorded for the failed plan: it is tried again on the next tick.
    del sched_env.start_errors["plan-1"]
    sched_env.tick()
    assert sched_env.started == ["plan-2", "plan-1"]


def test_nonexistent_local_start_time_is_isolated_to_its_plan(sched_env, caplog):
    # 2027-03-28 02:30 Europe/Berlin falls into the DST gap.
    sched_env.save(make_plan(window_start="2027-03-28T02:30", window_end="2027-03-28T05:00"), PlanState.SCHEDULED)
    sched_env.save(replace(make_plan(), plan_id="plan-2"), PlanState.SCHEDULED)
    sched_env.clock.set_utc("2027-03-28T01:00:00")
    with caplog.at_level(logging.ERROR, logger="pmworker.scheduler"):
        assert sched_env.tick() == {}
    assert sched_env.started == ["plan-2"]
    assert sched_env.store.plan_state("plan-1") == PlanState.SCHEDULED
    assert sched_env.sink.alerts == []
    assert any("NonexistentLocalTime" in r.getMessage() for r in caplog.records)


def test_load_plan_failure_is_isolated_to_its_plan(sched_env, monkeypatch, caplog):
    sched_env.save(make_plan(), PlanState.SCHEDULED)
    sched_env.save(replace(make_plan(), plan_id="plan-2"), PlanState.SCHEDULED)
    real_load = sched_env.store.load_plan

    def flaky_load(plan_id):
        if plan_id == "plan-1":
            raise ValueError("kaputtes Plan-JSON")
        return real_load(plan_id)

    monkeypatch.setattr(sched_env.store, "load_plan", flaky_load)
    with caplog.at_level(logging.ERROR, logger="pmworker.scheduler"):
        assert sched_env.tick() == {}
    assert sched_env.started == ["plan-2"]
    assert any("ValueError" in r.getMessage() for r in caplog.records)


def test_tick_never_raises_even_if_listing_plans_fails(sched_env, monkeypatch):
    def broken():
        raise RuntimeError("db weg")

    monkeypatch.setattr(sched_env.store, "list_plans", broken)
    assert sched_env.tick() == {}


# -- fix round 1 (R35): SCHEDULED is always a fresh start, even with started_at set ----------


def _rescheduled(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.SCHEDULED)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-01T10:00"))  # stale start time of an earlier run


def test_rescheduled_plan_with_old_started_at_does_not_start_before_window(sched_env):
    _rescheduled(sched_env)
    sched_env.clock.set_local("2027-01-09T21:59")
    assert sched_env.tick() == {} and sched_env.started == []
    assert sched_env.store.plan_state("plan-1") == PlanState.SCHEDULED


def test_rescheduled_plan_with_old_started_at_past_grace_is_missed(sched_env):
    _rescheduled(sched_env)
    sched_env.clock.set_local("2027-01-09T22:16")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    assert sched_env.started == [] and sched_env.sink.events() == [AlertEvent.START_MISSED]


def test_rescheduled_plan_with_old_started_at_starts_inside_grace(sched_env):
    _rescheduled(sched_env)
    sched_env.clock.set_local("2027-01-09T22:10")
    assert sched_env.tick() == {} and sched_env.started == ["plan-1"]


def test_rescheduled_plan_with_old_started_at_and_missing_credentials_waits_with_one_alert(sched_env):
    _rescheduled(sched_env); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-09T22:00")
    assert sched_env.tick() == {"plan-1": PlanState.WAITING_FOR_CREDENTIALS}
    sched_env.tick()
    assert sched_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS] and sched_env.started == []


def test_repeated_ticks_hand_over_a_resumed_waiting_plan_only_once(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    sched_env.clock.set_local("2027-01-10T04:00")
    sched_env.tick(); sched_env.tick(); sched_env.tick()
    assert sched_env.started == ["plan-1"]


# -- fix round 2 (R36): "started" means started in the current window ----------------------------


def _rescheduled_next_week(sched_env):
    sched_env.save(make_plan(window_start="2027-01-16T22:00", window_end="2027-01-17T05:00"), PlanState.SCHEDULED)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))  # start of the earlier window


def test_rescheduled_plan_parked_in_waiting_is_missed_when_credentials_arrive_after_grace(sched_env):
    _rescheduled_next_week(sched_env); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-16T22:00")
    assert sched_env.tick() == {"plan-1": PlanState.WAITING_FOR_CREDENTIALS}
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-16T22:30")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    sched_env.tick()
    assert sched_env.started == []
    assert sched_env.sink.events().count(AlertEvent.START_MISSED) == 1
    assert sched_env.store.plan_state("plan-1") == PlanState.START_MISSED


def test_rescheduled_plan_parked_in_waiting_is_missed_after_grace_even_without_credentials(sched_env):
    _rescheduled_next_week(sched_env); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-16T22:00"); sched_env.tick()
    sched_env.clock.set_local("2027-01-16T22:30")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    assert sched_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS, AlertEvent.START_MISSED]


def test_rescheduled_plan_parked_in_waiting_starts_when_credentials_arrive_inside_grace(sched_env):
    _rescheduled_next_week(sched_env); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-16T22:00"); sched_env.tick()
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-16T22:10")
    assert sched_env.tick() == {} and sched_env.started == ["plan-1"]


def test_run_in_new_window_then_crash_recovery_resumes_instead_of_missing(engine_env):
    plan = make_plan(waves=1, vms_per_wave=1, window_start="2027-01-16T22:00", window_end="2027-01-17T05:00")
    engine_env.save(plan, PlanState.SCHEDULED)
    engine_env.store.mark_started(plan.plan_id, engine_env.utc("2027-01-09T22:00"))  # stale, earlier window
    handed: list[str] = []
    scheduler = Scheduler(
        engine_env.store, engine_env.vault, engine_env.alerts, engine_env.clock, handed.append
    )

    engine_env.clock.set_local("2027-01-16T22:05")
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE  # engine run inside the grace
    # Simulate a worker crash during the run: the plan was RUNNING and is parked again.
    engine_env.store.set_plan_state(plan.plan_id, PlanState.RUNNING)
    assert recover_after_restart(engine_env.store, engine_env.alerts) == [plan.plan_id]

    # The finished run cleared the vault (DONE); in a real crash it would be empty as well. The admin enters the
    # credentials again, which is the precondition of this test.
    engine_env.vault.put(plan.plan_id, "pve_token", "test-credential-value", entered_by="test")
    engine_env.clock.set_local("2027-01-16T22:40")  # past the grace, credentials in the vault again
    assert scheduler.tick() == {}
    assert handed == [plan.plan_id]
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS


# -- I4 / R40: a worker restart before the start time parks a SCHEDULED plan ---------------------------


def _restart_before_start(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.vault.clear("plan-1")  # the restart emptied the RAM vault
    sched_env.clock.set_local("2027-01-09T18:00")
    assert recover_after_restart(sched_env.store, sched_env.alerts) == ["plan-1"]


def test_restart_before_start_parks_scheduled_plan_with_alert(sched_env):
    _restart_before_start(sched_env)
    assert sched_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS
    assert sched_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS]
    assert [e.kind for e in sched_env.store.events("plan-1")] == ["waiting_for_credentials"]


def test_parked_scheduled_plan_starts_at_window_start_once_credentials_are_there(sched_env):
    _restart_before_start(sched_env)
    sched_env.clock.set_local("2027-01-09T21:00")
    assert sched_env.tick() == {} and sched_env.started == []
    sched_env.fill_credentials("plan-1")
    sched_env.clock.set_local("2027-01-09T21:59"); sched_env.tick()
    assert sched_env.started == []  # never before the window start
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    assert sched_env.started == ["plan-1"]


def test_parked_scheduled_plan_without_credentials_is_missed_after_grace_without_second_waiting_alert(sched_env):
    _restart_before_start(sched_env)
    for local in ("2027-01-09T22:00", "2027-01-09T22:10"):
        sched_env.clock.set_local(local)
        assert sched_env.tick() == {}
    sched_env.clock.set_local("2027-01-09T22:16")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    assert sched_env.started == []
    assert sched_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS, AlertEvent.START_MISSED]


# -- I6 / R42: an alert never depends on a successful store write -------------------------------------

STORE_NOTE = "(Speichern im Zustandsspeicher fehlgeschlagen)"


def _flaky_scheduler(sched_env):
    flaky = FlakyStore(sched_env.store)
    scheduler = Scheduler(flaky, sched_env.vault, sched_env.alerts, sched_env.clock, sched_env.started.append)
    return flaky, scheduler


def test_start_missed_alert_goes_out_although_the_event_write_fails(sched_env, caplog):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    flaky, scheduler = _flaky_scheduler(sched_env)
    flaky.fail_once("append_event")
    sched_env.clock.set_local("2027-01-09T22:16")
    with caplog.at_level(logging.ERROR, logger="pmworker.scheduler"):
        assert scheduler.tick() == {"plan-1": PlanState.START_MISSED}
    assert flaky.failures == ["append_event"]
    assert sched_env.store.plan_state("plan-1") == PlanState.START_MISSED
    assert sched_env.sink.events() == [AlertEvent.START_MISSED]
    assert sched_env.sink.alerts[0].message.endswith(STORE_NOTE)
    assert caplog.records and all(r.exc_info is None for r in caplog.records)
    scheduler.tick()
    assert sched_env.sink.events() == [AlertEvent.START_MISSED]  # START_MISSED is final, no repeat


def test_start_missed_alert_goes_out_although_the_state_write_fails(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    flaky, scheduler = _flaky_scheduler(sched_env)
    flaky.fail_once("transition_plan")  # Plan 2: state now written via transition_plan (R6)
    sched_env.clock.set_local("2027-01-09T22:16")
    assert scheduler.tick() == {}
    assert sched_env.store.plan_state("plan-1") == PlanState.SCHEDULED
    assert sched_env.sink.events() == [AlertEvent.START_MISSED]
    assert sched_env.sink.alerts[0].message.endswith(STORE_NOTE)
    # Retried on the next tick, now stored.
    assert scheduler.tick() == {"plan-1": PlanState.START_MISSED}
    assert not sched_env.sink.alerts[1].message.endswith(STORE_NOTE)


def test_waiting_alert_goes_out_although_the_event_write_fails(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED); sched_env.vault.clear("plan-1")
    flaky, scheduler = _flaky_scheduler(sched_env)
    flaky.fail_once("append_event")
    sched_env.clock.set_local("2027-01-09T22:00")
    assert scheduler.tick() == {"plan-1": PlanState.WAITING_FOR_CREDENTIALS}
    assert sched_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS]
    assert sched_env.sink.alerts[0].message.endswith(STORE_NOTE)


# -- I7 / R43: a handed-off plan the engine never took over is still missed ----------------------------


def test_handed_off_plan_still_scheduled_after_grace_becomes_start_missed(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    assert sched_env.started == ["plan-1"]  # the engine failed before its first state write: still SCHEDULED
    sched_env.clock.set_local("2027-01-09T22:15")
    assert sched_env.tick() == {}  # inside the grace (inclusive): nothing happens
    sched_env.clock.set_local("2027-01-09T22:16")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    assert sched_env.sink.events() == [AlertEvent.START_MISSED]
    assert sched_env.store.plan_state("plan-1") == PlanState.START_MISSED
    assert "plan-1" not in sched_env.scheduler._handed_off
    sched_env.tick()
    assert sched_env.started == ["plan-1"] and sched_env.sink.events() == [AlertEvent.START_MISSED]


def test_handed_off_plan_without_window_is_never_missed(sched_env):
    sched_env.save(make_plan(), PlanState.SCHEDULED)
    sched_env.tick()
    sched_env.clock.set_local("2030-01-01T00:00")
    assert sched_env.tick() == {} and sched_env.sink.alerts == [] and sched_env.started == ["plan-1"]


def test_handed_off_waiting_plan_is_not_touched_by_the_r43_rule(sched_env):
    _rescheduled_next_week(sched_env); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-16T22:00"); sched_env.tick()  # -> WAITING
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-16T22:10"); sched_env.tick()
    assert sched_env.started == ["plan-1"]  # handed off in WAITING
    sched_env.clock.set_local("2027-01-16T22:30")
    assert sched_env.tick() == {} and sched_env.store.plan_state("plan-1") == PlanState.WAITING_FOR_CREDENTIALS


# -- Plan 2, Task 3: compare-and-set against admins, and forget() -------------------------------------


class _AdminRacesListing(FlakyStore):
    """list_plans() returns the listing, then an admin cancels the plan before the scheduler acts on it."""

    def list_plans(self):  # noqa: ANN201
        plans = self._store.list_plans()
        self._store.set_plan_state("plan-1", PlanState.CANCELLED)
        return plans


@pytest.mark.parametrize("credentials, at", [(True, "2027-01-09T22:16"), (False, "2027-01-09T22:00")])
def test_transition_lost_to_admin_writes_no_event_and_no_alert(sched_env, credentials, at):
    # credentials=True: START_MISSED is lost; credentials=False: WAITING_FOR_CREDENTIALS is lost.
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    if not credentials:
        sched_env.vault.clear("plan-1")
    scheduler = Scheduler(
        _AdminRacesListing(sched_env.store), sched_env.vault, sched_env.alerts, sched_env.clock,
        sched_env.started.append,
    )
    sched_env.clock.set_local(at)
    assert scheduler.tick() == {}
    assert sched_env.store.plan_state("plan-1") == PlanState.CANCELLED
    assert sched_env.store.events("plan-1") == []
    assert sched_env.sink.alerts == [] and sched_env.started == []


def test_transition_lost_in_a_stale_hand_off_writes_no_event_and_no_alert(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    assert sched_env.started == ["plan-1"]
    scheduler = sched_env.scheduler
    scheduler._store = _AdminRacesListing(sched_env.store)
    sched_env.clock.set_local("2027-01-09T22:16")
    assert scheduler.tick() == {}
    assert sched_env.store.plan_state("plan-1") == PlanState.CANCELLED
    assert sched_env.store.events("plan-1") == [] and sched_env.sink.alerts == []


def test_forget_lets_a_waiting_plan_be_handed_off_again(sched_env):
    sched_env.save(make_plan(), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.tick()
    assert sched_env.started == ["plan-1"]  # handed off in WAITING
    sched_env.vault.clear("plan-1")  # the engine found the credentials missing: plan stays WAITING
    sched_env.tick()
    sched_env.fill_credentials("plan-1")
    sched_env.tick()
    assert sched_env.started == ["plan-1"]  # control: without forget() the unchanged state is not handed off again
    sched_env.scheduler.forget("plan-1")
    sched_env.scheduler.forget("unbekannt")  # unknown plan: no error
    sched_env.tick()
    assert sched_env.started == ["plan-1", "plan-1"]
