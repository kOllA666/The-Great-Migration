import json
from datetime import UTC, datetime

import pytest
from fakes import make_plan, make_profile

from pmcore.models import (
    MaintenanceWindow,
    MigrationPath,
    NonexistentLocalTime,
    Wave,
    plan_from_dict,
    plan_to_dict,
    profile_from_dict,
    profile_to_dict,
    started_in_current_window,
    validate_plan,
)


def test_plan_roundtrip_through_dict_is_lossless():
    plan = make_plan()
    assert plan_from_dict(json.loads(json.dumps(plan_to_dict(plan)))) == plan


def test_plan_with_window_roundtrip_through_dict_is_lossless():
    plan = make_plan(window_start="2027-01-09T22:00", window_minutes=90)
    assert plan.window is not None
    assert plan_from_dict(json.loads(json.dumps(plan_to_dict(plan)))) == plan


def test_profile_roundtrip_through_dict_is_lossless():
    p = make_profile()
    assert profile_from_dict(json.loads(json.dumps(profile_to_dict(p)))) == p


def test_valid_plan_has_no_errors():
    assert validate_plan(make_plan()) == []


@pytest.mark.parametrize("path", [MigrationPath.LIVE, MigrationPath.DELTA])
def test_paths_b_and_c_are_rejected_in_teilprojekt_1(path):
    errors = validate_plan(make_plan(path=path))
    assert any("in Teilprojekt 1 nicht verfügbar" in e for e in errors)


def test_empty_plan_and_empty_wave_are_rejected():
    assert any("mindestens eine Welle" in e for e in validate_plan(make_plan(waves=())))
    assert any("Welle 1 ist leer" in e for e in validate_plan(make_plan(waves=(Wave(vms=()),))))


def test_duplicate_vmid_and_vm_key_are_rejected():
    errors = validate_plan(make_plan(duplicate_vm=True))
    assert any("VM-ID 9001 ist doppelt" in e for e in errors)
    assert any("doppelt" in e and "w1-vm1" in e for e in errors)


def test_max_parallel_must_be_positive():
    assert any("Parallelität" in e for e in validate_plan(make_plan(max_parallel=0)))


def test_window_end_must_be_after_start():
    w = MaintenanceWindow(datetime(2027, 1, 9, 22, 0), datetime(2027, 1, 9, 21, 0))
    assert any("Ende des Wartungsfensters" in e for e in validate_plan(make_plan(window=w)))


def test_nonexistent_local_time_on_dst_start_is_rejected():
    w = MaintenanceWindow(datetime(2027, 3, 28, 2, 30), datetime(2027, 3, 28, 5, 0))
    with pytest.raises(NonexistentLocalTime):
        w.start_utc()
    assert any("Zeitumstellung" in e for e in validate_plan(make_plan(window=w)))


def test_ambiguous_local_time_on_dst_end_uses_first_occurrence():
    w = MaintenanceWindow(datetime(2027, 10, 31, 2, 30), datetime(2027, 10, 31, 5, 0))
    assert w.start_utc() == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)  # 02:30 MESZ


def test_window_utc_conversion_in_winter_time():
    w = MaintenanceWindow(datetime(2027, 1, 9, 22, 0), datetime(2027, 1, 10, 6, 0))
    assert w.start_utc() == datetime(2027, 1, 9, 21, 0, tzinfo=UTC)
    assert w.end_utc() == datetime(2027, 1, 10, 5, 0, tzinfo=UTC)


def test_make_plan_factory_names_and_vmids():
    plan = make_plan(waves=2, vms_per_wave=2)
    keys = [vm.vm_key for wave in plan.waves for vm in wave.vms]
    ids = [vm.vmid for wave in plan.waves for vm in wave.vms]
    assert keys == ["w1-vm1", "w1-vm2", "w2-vm1", "w2-vm2"]
    assert ids == [9001, 9002, 9003, 9004]


# -- started_in_current_window (R36) ---------------------------------------------------------


def test_never_started_plan_is_not_started_in_any_window():
    assert not started_in_current_window(make_plan(window_start="2027-01-09T22:00"), None)
    assert not started_in_current_window(make_plan(), None)


def test_started_plan_without_window_counts_as_started():
    assert started_in_current_window(make_plan(), datetime(2020, 1, 1, tzinfo=UTC))


def test_start_marker_before_the_window_start_is_stale():
    plan = make_plan(window_start="2027-01-09T22:00")  # 21:00 UTC
    assert not started_in_current_window(plan, datetime(2027, 1, 9, 20, 59, 59, tzinfo=UTC))
    assert not started_in_current_window(plan, datetime(2027, 1, 1, tzinfo=UTC))


def test_start_marker_at_or_after_the_window_start_counts():
    plan = make_plan(window_start="2027-01-09T22:00")  # 21:00 UTC
    assert started_in_current_window(plan, datetime(2027, 1, 9, 21, 0, 0, tzinfo=UTC))
    assert started_in_current_window(plan, datetime(2027, 1, 9, 21, 5, tzinfo=UTC))


# --- M2: validate_plan reports, never raises -------------------------------------------------------------


@pytest.mark.parametrize("tz", ["Mars/Olympus_Mons", "", "../etc/passwd"])
def test_unknown_time_zone_is_reported_not_raised(tz):
    w = MaintenanceWindow(datetime(2027, 1, 9, 22, 0), datetime(2027, 1, 10, 6, 0), tz=tz)
    errors = validate_plan(make_plan(window=w))
    assert any("Zeitzone" in e and "unbekannt" in e for e in errors)
    assert not any("Zeitumstellung" in e for e in errors)


def test_window_times_with_offset_get_a_clear_message():
    aware = datetime(2027, 1, 9, 22, 0, tzinfo=UTC)
    w = MaintenanceWindow(aware, datetime(2027, 1, 10, 6, 0))
    errors = validate_plan(make_plan(window=w))
    assert "Fensterzeiten müssen ohne Zeitzonen-Offset angegeben werden." in errors
    assert not any("Zeitumstellung" in e for e in errors)
