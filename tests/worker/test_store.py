import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fakes import FakeClock, make_plan

from pmcore.states import PlanState, StepName, StepStatus, VmState
from pmworker.store import Store, StepRecord


def test_plan_and_state_survive_reopen(tmp_path):
    db = tmp_path / "w.sqlite"
    s = Store(db)
    s.save_plan(make_plan(), PlanState.SCHEDULED)
    s.close()
    s2 = Store(db)
    assert s2.load_plan("plan-1") == make_plan() and s2.plan_state("plan-1") == PlanState.SCHEDULED


def test_step_and_vm_state_default_to_pending_and_persist(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.RUNNING)
    assert s.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.PENDING
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    assert s.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.RUNNING


def test_vm_state_defaults_to_pending_and_survives_reopen(tmp_path):
    db = tmp_path / "w.sqlite"
    s = Store(db)
    s.save_plan(make_plan(), PlanState.RUNNING)
    assert s.vm_state("plan-1", "w1-vm1") == VmState.PENDING
    s.set_vm_state("plan-1", "w1-vm1", VmState.NEEDS_ADMIN)
    s.set_vm_state("plan-1", "w1-vm1", VmState.RUNNING)  # overwrite
    s.set_step("plan-1", "w1-vm1", StepName.VERIFY, StepStatus.TIMED_OUT, detail="x")
    s.close()
    s2 = Store(db)
    assert s2.vm_state("plan-1", "w1-vm1") == VmState.RUNNING
    assert s2.step_status("plan-1", "w1-vm1", StepName.VERIFY) == StepStatus.TIMED_OUT


def test_free_text_is_redacted_before_write(tmp_path):
    db = tmp_path / "w.sqlite"
    s = Store(db, redact=lambda t: t.replace("S3cr3t", "***"))
    s.save_plan(make_plan(), PlanState.RUNNING)
    s.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.FAILED, detail="pw S3cr3t")
    s.append_event("plan-1", "info", "token S3cr3t", actor="admin-a")
    assert [e.message for e in s.events("plan-1")] == ["token ***"]
    s.close()
    assert b"S3cr3t" not in db.read_bytes()
    for suffix in ("-wal", "-shm"):
        side = db.with_name(db.name + suffix)
        if side.exists():
            assert b"S3cr3t" not in side.read_bytes()


def test_events_keep_order_and_actor(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.RUNNING)
    s.append_event("plan-1", "started", "Plan gestartet", actor="admin-a")
    s.append_event("plan-1", "done", "fertig")
    assert [(e.kind, e.actor) for e in s.events("plan-1")] == [("started", "admin-a"), ("done", None)]


def test_event_timestamps_are_aware_utc(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.RUNNING)
    given = datetime(2027, 1, 9, 22, 0, tzinfo=timezone(timedelta(hours=1)))
    s.append_event("plan-1", "a", "explicit", at=given)
    before = datetime.now(UTC)
    s.append_event("plan-1", "b", "default")
    first, second = s.events("plan-1")
    assert first.at == given and first.at.utcoffset() == timedelta(0)
    assert before <= second.at <= datetime.now(UTC) and second.at.utcoffset() == timedelta(0)


def test_started_at_roundtrip(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.RUNNING)
    assert s.started_at("plan-1") is None
    at = datetime(2027, 1, 9, 21, 0, tzinfo=UTC)
    s.mark_started("plan-1", at)
    assert s.started_at("plan-1") == at


def test_naive_datetime_is_rejected(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.RUNNING)
    with pytest.raises(ValueError):
        s.mark_started("plan-1", datetime(2027, 1, 9, 21, 0))
    with pytest.raises(ValueError):
        s.append_event("plan-1", "k", "m", at=datetime(2027, 1, 9, 21, 0))


def test_set_plan_state_list_plans_and_replace_keeps_progress(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.SCHEDULED)
    s.mark_started("plan-1", datetime(2027, 1, 9, 21, 0, tzinfo=UTC))
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.DONE)
    s.set_plan_state("plan-1", PlanState.HALTED)
    assert s.list_plans() == [("plan-1", PlanState.HALTED)]
    s.save_plan(make_plan(max_parallel=5), PlanState.RUNNING)  # replace
    assert s.load_plan("plan-1").max_parallel == 5
    assert s.plan_state("plan-1") == PlanState.RUNNING
    assert s.started_at("plan-1") == datetime(2027, 1, 9, 21, 0, tzinfo=UTC)
    assert s.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.DONE


def test_unknown_plan_fails_loud(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    with pytest.raises(KeyError):
        s.load_plan("nope")
    with pytest.raises(KeyError):
        s.plan_state("nope")
    with pytest.raises(KeyError):
        s.set_plan_state("nope", PlanState.DONE)
    with pytest.raises(KeyError):
        s.mark_started("nope", datetime(2027, 1, 9, tzinfo=UTC))
    with pytest.raises(KeyError):
        s.started_at("nope")
    with pytest.raises(sqlite3.IntegrityError):
        s.append_event("nope", "k", "m")


def test_wal_mode_and_schema_version(tmp_path):
    db = tmp_path / "w.sqlite"
    Store(db).close()
    raw = sqlite3.connect(db)
    try:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert raw.execute("SELECT version FROM schema_version").fetchall() == [(1,)]
    finally:
        raw.close()


def test_unknown_schema_version_is_refused(tmp_path):
    db = tmp_path / "w.sqlite"
    Store(db).close()
    raw = sqlite3.connect(db)
    raw.execute("UPDATE schema_version SET version = 99")
    raw.commit()
    raw.close()
    with pytest.raises(RuntimeError):
        Store(db)


def test_concurrent_writers_from_threads(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    s.save_plan(make_plan(), PlanState.RUNNING)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(25):
                s.append_event("plan-1", "t", f"{n}-{i}")
                s.set_step("plan-1", f"vm{n}", StepName.TRANSFER, StepStatus.RUNNING)
        except BaseException as exc:  # noqa: BLE001 - surfaced via assert below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive()
    assert errors == []
    assert len(s.events("plan-1")) == 8 * 25


# --- I5 / R41: durable step record (rework flag, data, timestamps) -----------------------------------


T0 = datetime(2027, 1, 9, 21, 0, tzinfo=UTC)


def _clocked_store(tmp_path, **kwargs):
    clock = FakeClock(T0)
    s = Store(tmp_path / "w.sqlite", clock=clock, **kwargs)
    s.save_plan(make_plan(), PlanState.RUNNING)
    return s, clock


def test_step_record_defaults_for_an_unknown_step(tmp_path):
    s, _ = _clocked_store(tmp_path)
    assert s.step_record("plan-1", "w1-vm1", StepName.TRANSFER) == StepRecord(
        StepStatus.PENDING, "", False, {}, None, None
    )


def test_step_record_keeps_rework_and_data_and_none_means_unchanged(tmp_path):
    s, _ = _clocked_store(tmp_path)
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.RUNNING)
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE, "ok",
               needs_rework=True, data={"ip": {"nic0": "10.0.0.5/24"}, "dns": ["10.0.0.1"]})
    rec = s.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP)
    assert (rec.status, rec.detail, rec.needs_rework) == (StepStatus.DONE, "ok", True)
    assert rec.data == {"ip": {"nic0": "10.0.0.5/24"}, "dns": ["10.0.0.1"]}
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE, "erneut")  # None: leave unchanged
    rec = s.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP)
    assert rec.needs_rework is True and rec.data == {"ip": {"nic0": "10.0.0.5/24"}, "dns": ["10.0.0.1"]}
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE, needs_rework=False, data={})
    rec = s.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP)
    assert rec.needs_rework is False and rec.data == {}


def test_step_record_survives_reopen(tmp_path):
    db = tmp_path / "w.sqlite"
    s, _ = _clocked_store(tmp_path)
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE, needs_rework=True, data={"a": 1})
    s.close()
    rec = Store(db).step_record("plan-1", "w1-vm1", StepName.GUEST_PREP)
    assert rec.needs_rework is True and rec.data == {"a": 1}


@pytest.mark.parametrize("secret", ["S3cr3t-Wert", r'pa"ss\wört-S3cr3t'])
def test_step_data_is_redacted_before_write(tmp_path, secret):
    db = tmp_path / "w.sqlite"
    s, _ = _clocked_store(tmp_path, redact=lambda t: t.replace(secret, "***"))
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE,
               data={"ip": "10.0.0.5", "note": f"login {secret}", secret: "als Schlüssel"})
    rec = s.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP)
    assert rec.data == {"ip": "10.0.0.5", "note": "login ***", "***": "als Schlüssel"}
    s.close()
    for f in [db, *db.parent.glob("w.sqlite-*")]:
        raw = f.read_bytes()
        assert secret.encode() not in raw and b"S3cr3t" not in raw


@pytest.mark.parametrize("secret, data, expected", [
    # R46: VM-IDs start at 9001 in real plans, so a numeric secret can match a number in the step data.
    ("9001", {"vmid": 9001, "n": 90011, "ip": "10.0.0.5"}, {"vmid": "***", "n": "***1", "ip": "10.0.0.5"}),
    ("true", {"ok": True, "flag": False}, {"ok": "***", "flag": False}),
    ("1.5", {"ratio": 1.5, "list": [1.5, 2]}, {"ratio": "***", "list": ["***", 2]}),
    # A secret spanning two JSON strings is caught by the whole-text pass; here the result is still valid JSON.
    ('a", "b', {"x": ["a", "b"]}, {"x": ["***"]}),
])
def test_step_data_with_an_awkward_secret_stays_valid_json_and_redacted(tmp_path, secret, data, expected):
    s, _ = _clocked_store(tmp_path, redact=lambda t: t.replace(secret, "***"))
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE, data=data)
    assert s.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP).data == expected
    # The raw column, not the whole file: the saved test plan legitimately contains "vmid": 9001.
    (raw,) = s._conn.execute("SELECT data_json FROM steps").fetchone()
    assert json.loads(raw) == expected
    s.close()


@pytest.mark.parametrize("secret, data", [
    ('pw"', {"note": "see pw"}),  # a password ending in a quote matches across the closing quote
    ('"', {"a": "b"}),  # a secret that is pure JSON punctuation
])
def test_step_data_that_redaction_would_break_is_not_written_and_fails_loud(tmp_path, secret, data):
    s, _ = _clocked_store(tmp_path, redact=lambda t: t.replace(secret, "***"))
    s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.RUNNING)
    with pytest.raises(ValueError, match="nicht gespeichert") as err:
        s.set_step("plan-1", "w1-vm1", StepName.GUEST_PREP, StepStatus.DONE, data=data)
    assert secret not in str(err.value)
    rec = s.step_record("plan-1", "w1-vm1", StepName.GUEST_PREP)  # still readable, nothing half-written
    assert rec.status == StepStatus.RUNNING and rec.data == {}
    s.close()


def test_step_timestamps_come_from_the_clock(tmp_path):
    s, clock = _clocked_store(tmp_path)
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.PENDING)
    rec = s.step_record("plan-1", "w1-vm1", StepName.TRANSFER)
    assert (rec.started_at, rec.finished_at) == (None, None)
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    clock.advance(timedelta(minutes=5))
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)  # started_at only set while empty
    rec = s.step_record("plan-1", "w1-vm1", StepName.TRANSFER)
    assert (rec.started_at, rec.finished_at) == (T0, None)
    clock.advance(timedelta(minutes=5))
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.DONE)
    rec = s.step_record("plan-1", "w1-vm1", StepName.TRANSFER)
    assert (rec.started_at, rec.finished_at) == (T0, T0 + timedelta(minutes=10))
    assert rec.started_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize("status", [StepStatus.DONE, StepStatus.FAILED, StepStatus.TIMED_OUT])
def test_every_end_status_sets_finished_at(tmp_path, status):
    s, clock = _clocked_store(tmp_path)
    s.set_step("plan-1", "w1-vm1", StepName.VERIFY, status)
    assert s.step_record("plan-1", "w1-vm1", StepName.VERIFY).finished_at == T0


def test_event_default_time_comes_from_the_clock(tmp_path):
    s, clock = _clocked_store(tmp_path)
    clock.advance(timedelta(seconds=42))
    s.append_event("plan-1", "k", "m")
    assert s.events("plan-1")[0].at == T0 + timedelta(seconds=42)


def test_steps_table_has_the_r41_columns_and_schema_version_stays_1(tmp_path):
    db = tmp_path / "w.sqlite"
    Store(db).close()
    raw = sqlite3.connect(db)
    try:
        columns = [row[1] for row in raw.execute("PRAGMA table_info(steps)")]
        assert columns[-4:] == ["needs_rework", "data_json", "started_at", "finished_at"]
        assert raw.execute("SELECT version FROM schema_version").fetchall() == [(1,)]
    finally:
        raw.close()
