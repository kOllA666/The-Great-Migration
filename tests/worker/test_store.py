import json
import sqlite3
import threading
from dataclasses import replace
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


# --- Plan 2, Task 3: compare-and-set, VM reset and read helpers for the admin API ---------------------


@pytest.fixture
def clock():
    return FakeClock(T0)


@pytest.fixture
def store(tmp_path, clock):
    s = Store(tmp_path / "w.sqlite", clock=clock)
    s.save_plan(make_plan(), PlanState.SCHEDULED)
    try:
        yield s
    finally:
        s.close()


def test_transition_plan_only_from_allowed_states(store):
    assert store.transition_plan("plan-1", {PlanState.SCHEDULED}, PlanState.RUNNING) is True
    assert store.plan_state("plan-1") == PlanState.RUNNING
    assert store.transition_plan("plan-1", {PlanState.SCHEDULED}, PlanState.CANCELLED) is False
    assert store.plan_state("plan-1") == PlanState.RUNNING
    assert store.transition_plan("plan-1", [PlanState.HALTED, PlanState.RUNNING], PlanState.DONE) is True
    assert store.plan_state("plan-1") == PlanState.DONE
    assert store.transition_plan("plan-1", set(), PlanState.RUNNING) is False
    assert store.plan_state("plan-1") == PlanState.DONE


def test_transition_plan_unknown_plan_raises_keyerror(store):
    with pytest.raises(KeyError):
        store.transition_plan("nope", {PlanState.SCHEDULED}, PlanState.RUNNING)
    with pytest.raises(KeyError):
        store.transition_plan("nope", set(), PlanState.RUNNING)


def test_replace_plan_if_swaps_plan_and_state_together(store):
    store.mark_started("plan-1", T0)
    store.set_vm_state("plan-1", "w1-vm1", VmState.DONE)
    store.set_plan_state("plan-1", PlanState.PAUSED_WINDOW_END)
    moved = make_plan(window_start="2027-02-01T22:00", window_end="2027-02-02T06:00")
    assert store.replace_plan_if(moved, {PlanState.PAUSED_WINDOW_END}, PlanState.SCHEDULED) is True
    assert store.load_plan("plan-1") == moved and store.plan_state("plan-1") == PlanState.SCHEDULED
    # Start time and VM progress survive: the plan stays "already started" and finished VMs are not redone.
    assert store.started_at("plan-1") == T0 and store.vm_state("plan-1", "w1-vm1") == VmState.DONE


def test_replace_plan_if_lost_compare_and_set_changes_nothing(store):
    original = store.load_plan("plan-1")
    moved = make_plan(window_start="2027-02-01T22:00", window_end="2027-02-02T06:00")
    assert store.replace_plan_if(moved, {PlanState.HALTED}, PlanState.SCHEDULED) is False
    assert store.load_plan("plan-1") == original and store.plan_state("plan-1") == PlanState.SCHEDULED


def test_replace_plan_if_unknown_plan_raises_keyerror(store):
    with pytest.raises(KeyError):
        store.replace_plan_if(replace(make_plan(), plan_id="nope"), {PlanState.HALTED}, PlanState.SCHEDULED)


def test_reset_vm_drops_steps_and_sets_pending(store):
    store.set_vm_state("plan-1", "w1-vm1", VmState.NEEDS_ADMIN)
    store.set_vm_state("plan-1", "w1-vm2", VmState.FAILED)
    store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.DONE, data={"a": 1})
    store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.FAILED, detail="x")
    store.set_step("plan-1", "w1-vm2", StepName.TRANSFER, StepStatus.FAILED, detail="y")
    store.reset_vm("plan-1", "w1-vm1")
    assert store.vm_state("plan-1", "w1-vm1") == VmState.PENDING
    assert store.vm_states("plan-1") == {"w1-vm1": VmState.PENDING, "w1-vm2": VmState.FAILED}
    assert store.step_record("plan-1", "w1-vm1", StepName.PRECHECK) == StepRecord(
        StepStatus.PENDING, "", False, {}, None, None
    )
    assert store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.PENDING
    # The other VM is untouched.
    assert set(store.step_records("plan-1")) == {("w1-vm2", StepName.TRANSFER)}
    assert store.step_records("plan-1")[("w1-vm2", StepName.TRANSFER)].detail == "y"


def test_vm_states_and_step_records_list_everything_stored_for_the_plan(store, clock):
    assert store.vm_states("plan-1") == {} and store.step_records("plan-1") == {}
    store.set_vm_state("plan-1", "w1-vm1", VmState.RUNNING)
    store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.RUNNING)
    clock.advance(timedelta(seconds=5))
    store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.DONE, needs_rework=True, data={"ip": "10.0.0.1"})
    assert store.vm_states("plan-1") == {"w1-vm1": VmState.RUNNING}
    assert store.step_records("plan-1") == {
        ("w1-vm1", StepName.PRECHECK): StepRecord(
            StepStatus.DONE, "", True, {"ip": "10.0.0.1"}, T0, T0 + timedelta(seconds=5)
        )
    }
    assert all(isinstance(step, StepName) for _, step in store.step_records("plan-1"))


def test_events_since_pages_by_id(store):
    for n in range(5):
        store.append_event("plan-1", f"k{n}", f"m{n}", actor="admin-a" if n == 0 else None)
    first = store.events_since("plan-1", 0, 2)
    assert [e.kind for _, e in first] == ["k0", "k1"]
    assert first[0][1].actor == "admin-a"
    ids = [i for i, _ in first]
    assert ids == sorted(ids) and ids[0] < ids[1]
    second = store.events_since("plan-1", ids[-1], 2)  # after_id is exclusive
    assert [e.kind for _, e in second] == ["k2", "k3"]
    rest = store.events_since("plan-1", second[-1][0], 10)
    assert [e.kind for _, e in rest] == ["k4"]
    assert store.events_since("plan-1", rest[-1][0], 10) == []
    assert all(isinstance(i, int) for i, _ in first + second + rest)


def test_events_since_only_returns_events_of_the_plan(store):
    from dataclasses import replace as dc_replace

    store.save_plan(dc_replace(make_plan(), plan_id="plan-2"), PlanState.SCHEDULED)
    store.append_event("plan-2", "other", "x")
    store.append_event("plan-1", "mine", "y")
    assert [e.kind for _, e in store.events_since("plan-1", 0, 10)] == ["mine"]


def test_last_progress_at_takes_latest_of_events_and_steps(store, clock):
    assert store.last_progress_at("plan-1") is None
    store.append_event("plan-1", "k", "m")  # T0
    assert store.last_progress_at("plan-1") == T0
    clock.advance(timedelta(minutes=1))
    store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)  # started_at T0+1
    assert store.last_progress_at("plan-1") == T0 + timedelta(minutes=1)
    clock.advance(timedelta(minutes=9))
    store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.DONE)  # finished_at T0+10
    assert store.last_progress_at("plan-1") == T0 + timedelta(minutes=10)
    # An event with an explicit, later time (given in another offset) wins.
    later = datetime(2027, 1, 9, 23, 0, tzinfo=timezone(timedelta(hours=1)))  # = 22:00 UTC = T0 + 60 min
    store.append_event("plan-1", "k", "m", at=later)
    assert store.last_progress_at("plan-1") == T0 + timedelta(minutes=60)
    # An earlier explicit event changes nothing.
    store.append_event("plan-1", "k", "m", at=T0 - timedelta(days=1))
    assert store.last_progress_at("plan-1") == T0 + timedelta(minutes=60)
    assert store.last_progress_at("plan-1").utcoffset() == timedelta(0)


def test_last_progress_at_with_only_steps(store, clock):
    clock.advance(timedelta(minutes=3))
    store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    assert store.last_progress_at("plan-1") == T0 + timedelta(minutes=3)
