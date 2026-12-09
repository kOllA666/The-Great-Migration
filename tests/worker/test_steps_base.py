import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest

from fakes import FakeClock, FakeRollback, FakeStep, fake_steps, make_plan
from pmcore.states import StepName
from pmworker.clock import SystemClock
from pmworker.steps.base import (
    PATH_A_ORDER,
    ProbeResult,
    RollbackActions,
    Step,
    StepContext,
    StepOutcome,
)
from pmworker.vault import Secret


def _ctx(log_name: str = "test.steps") -> StepContext:
    plan = make_plan()
    return StepContext(
        plan=plan,
        vm=plan.waves[0].vms[0],
        credential=lambda key: Secret(key),
        log=logging.getLogger(log_name),
        cancel=threading.Event(),
        shared={},
    )


def test_path_a_order_matches_spec():
    assert [s.value for s in PATH_A_ORDER] == ["PRECHECK", "GUEST_PREP", "SHUTDOWN_SOURCE", "TRANSFER",
                                               "CREATE_VM", "DRIVER_FALLBACK", "FIRST_BOOT", "VERIFY"]


def test_fake_steps_satisfy_step_protocol_and_follow_path_a():
    steps = fake_steps(TRANSFER="fail")
    assert [s.name for s in steps] == list(PATH_A_ORDER)
    assert all(isinstance(s, Step) for s in steps)  # Step ist @runtime_checkable


# --- StepOutcome / StepContext ---

def test_step_outcome_defaults_and_data_not_shared():
    a, b = StepOutcome(ok=True), StepOutcome(ok=True)
    assert (a.message, a.needs_rework, a.data) == ("", False, {})
    a.data["x"] = 1
    assert b.data == {}


def test_step_context_shared_is_mutable():
    ctx = _ctx()
    ctx.shared["ip"] = "10.0.0.5"
    assert ctx.shared == {"ip": "10.0.0.5"}


def test_probe_result_values():
    assert [p.value for p in ProbeResult] == ["DONE", "NOT_DONE", "UNKNOWN"]


# --- clocks ---

def test_system_clock_is_utc_aware_and_a_clock():
    clock = SystemClock()
    now = clock.now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)


def test_fake_clock_rejects_naive_start():
    with pytest.raises(ValueError):
        FakeClock(datetime(2027, 1, 1))


def test_fake_clock_set_and_advance():
    clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
    clock.advance(timedelta(hours=2))
    assert clock.now() == datetime(2027, 1, 1, 2, tzinfo=UTC)
    clock.set_utc("2027-01-09T21:00")
    assert clock.now() == datetime(2027, 1, 9, 21, tzinfo=UTC)
    assert clock.now().tzinfo is not None


def test_fake_clock_set_local_winter_and_summer():
    clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
    clock.set_local("2027-01-09T22:00")  # CET = UTC+1
    assert clock.now() == datetime(2027, 1, 9, 21, tzinfo=UTC)
    clock.set_local("2027-07-09T22:00")  # CEST = UTC+2
    assert clock.now() == datetime(2027, 7, 9, 20, tzinfo=UTC)
    clock.set_local("2027-07-09T22:00", tz="UTC")
    assert clock.now() == datetime(2027, 7, 9, 22, tzinfo=UTC)


def test_fake_clock_set_local_nonexistent_dst_gap_documents_fold0():
    # 2027-03-28T02:30 does not exist in Europe/Berlin (clocks jump 02:00 -> 03:00).
    # zoneinfo with fold=0 uses the offset before the transition (CET, UTC+1),
    # so 02:30 maps to 01:30 UTC. Documented behavior, no engine logic.
    clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
    clock.set_local("2027-03-28T02:30")
    assert clock.now() == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)


def test_fake_clock_concurrent_now_reads():
    clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
    seen: list[datetime] = []

    def reader():
        for _ in range(200):
            seen.append(clock.now())

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive()
    assert len(seen) == 800 and set(seen) == {datetime(2027, 1, 1, tzinfo=UTC)}


# --- FakeStep ---

def test_fake_step_ok_counts_and_logs(caplog):
    step = FakeStep(StepName.PRECHECK, log_text="hallo log")
    ctx = _ctx()
    with caplog.at_level(logging.INFO, logger="test.steps"):
        out = step.run(ctx)
    assert out == StepOutcome(ok=True)
    assert (step.runs, step.probes) == (1, 0)
    assert "hallo log" in caplog.text
    assert step.probe(ctx) is ProbeResult.NOT_DONE
    assert step.probes == 1


def test_fake_step_rework_fail_raise():
    ctx = _ctx()
    assert FakeStep(StepName.VERIFY, "rework").run(ctx) == StepOutcome(ok=True, needs_rework=True)
    out = FakeStep(StepName.TRANSFER, "fail", log_text="boom-text").run(ctx)
    assert out.ok is False and "boom-text" in out.message
    with pytest.raises(RuntimeError, match="boom-text"):
        FakeStep(StepName.TRANSFER, "raise", log_text="boom-text").run(ctx)


def test_fake_step_is_mutable_after_construction():
    step = FakeStep(StepName.TRANSFER)
    step.timeout_s = 0.2
    step.probe_result = ProbeResult.DONE
    assert step.timeout_s == 0.2
    assert step.probe(_ctx()) is ProbeResult.DONE


def test_fake_step_hang_is_released_by_cancel():
    step = FakeStep(StepName.TRANSFER, "hang")
    ctx = _ctx()
    results: list[StepOutcome] = []
    t = threading.Thread(target=lambda: results.append(step.run(ctx)))
    t.start()
    t.join(0.2)
    assert t.is_alive() and step.runs == 1
    ctx.cancel.set()
    t.join(2)
    assert not t.is_alive()
    assert results[0].ok is False


def test_fake_steps_unknown_key_raises_and_returns_fresh_steps():
    with pytest.raises((ValueError, KeyError)):
        fake_steps(NOPE="ok")
    a, b = fake_steps(), fake_steps()
    assert a[0] is not b[0]
    assert all(s.behavior == "ok" for s in a)
    assert fake_steps(VERIFY="rework")[-1].behavior == "rework"


# --- FakeRollback ---

def test_fake_rollback_records_calls():
    rb = FakeRollback()
    assert isinstance(rb, RollbackActions)
    ctx = _ctx()
    rb.stop_and_detach_new(ctx)
    rb.start_source(ctx)
    assert rb.calls == ["stop_and_detach_new", "start_source"]


def test_fake_rollback_fail_records_then_raises():
    rb = FakeRollback(fail=True)
    ctx = _ctx()
    with pytest.raises(RuntimeError):
        rb.stop_and_detach_new(ctx)
    with pytest.raises(RuntimeError):
        rb.start_source(ctx)
    assert rb.calls == ["stop_and_detach_new", "start_source"]


def test_fake_step_hang_is_bounded_and_fails_instead_of_hanging(monkeypatch):
    import fakes

    monkeypatch.setattr(fakes, "HANG_LIMIT_S", 0.05)
    with pytest.raises(AssertionError, match="cancel wurde nie gesetzt"):
        FakeStep(StepName.TRANSFER, "hang").run(_ctx())
