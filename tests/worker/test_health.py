import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeClock, make_plan

from pmcore.states import PLAN_STATE_LABELS, PlanState, VmState
from pmworker.health import prtg_status
from pmworker.store import Store
from pmworker.vault import CredentialVault

CHANNEL_NAMES = [
    "Pläne laufend",
    "Pläne wartend auf Zugangsdaten",
    "Pläne angehalten",
    "Start verpasst",
    "VMs mit Admin-Bedarf",
    "Minuten seit letztem Fortschritt",
    "Alarmversand fehlgeschlagen",
]
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def vault() -> CredentialVault:
    return CredentialVault()


@pytest.fixture
def store(tmp_path, clock, vault):
    s = Store(tmp_path / "health.sqlite", redact=vault.redact, clock=clock)
    yield s
    s.close()


def add_plan(store: Store, plan_id: str, state: PlanState) -> None:
    store.save_plan(replace(make_plan(), plan_id=plan_id), state)


def status(store: Store, **kw) -> dict:
    args = {"version": "1.2.3", "package_set": "2026.12-1", "teams_failures": 0, "now": NOW}
    args.update(kw)
    return prtg_status(store, **args)


def channels(result: dict) -> dict[str, dict]:
    return {c["channel"]: c for c in result["prtg"]["result"]}


def test_channels_are_fixed_even_without_plans(store):
    result = status(store)
    assert list(result) == ["prtg"]
    assert [c["channel"] for c in result["prtg"]["result"]] == CHANNEL_NAMES
    assert all(c["value"] == 0 and isinstance(c["value"], int) for c in result["prtg"]["result"])
    assert result["prtg"]["text"] == "Worker 1.2.3, Paketstand: 2026.12-1"


def test_counts_and_limits(store):
    # one plan per state; RUNNING gets a second one
    for state in PlanState:
        add_plan(store, f"p-{state.value.lower()}", state)
    add_plan(store, "p-running-2", PlanState.RUNNING)
    # admin-need VMs: counted only in plans that are neither DONE nor CANCELLED
    store.set_vm_state("p-running", "a", VmState.FAILED)
    store.set_vm_state("p-running", "b", VmState.NEEDS_ADMIN)
    store.set_vm_state("p-running", "c", VmState.DONE)
    store.set_vm_state("p-running", "d", VmState.PENDING)
    store.set_vm_state("p-halted", "a", VmState.FAILED)
    store.set_vm_state("p-done", "a", VmState.FAILED)
    store.set_vm_state("p-cancelled", "a", VmState.NEEDS_ADMIN)

    result = status(store, teams_failures=3)

    assert result["prtg"]["result"] == [
        {"channel": "Pläne laufend", "value": 2, "unit": "Count"},
        {
            "channel": "Pläne wartend auf Zugangsdaten",
            "value": 1,
            "unit": "Count",
            "limitmode": 1,
            "limitmaxwarning": 0,
            "limitwarningmsg": "Plan wartet auf Zugangsdaten",
        },
        {
            "channel": "Pläne angehalten",
            "value": 2,  # HALTED + PAUSED_WINDOW_END
            "unit": "Count",
            "limitmode": 1,
            "limitmaxerror": 0,
            "limiterrormsg": "Plan angehalten",
        },
        {
            "channel": "Start verpasst",
            "value": 1,
            "unit": "Count",
            "limitmode": 1,
            "limitmaxerror": 0,
            "limiterrormsg": "Start verpasst",
        },
        {
            "channel": "VMs mit Admin-Bedarf",
            "value": 3,
            "unit": "Count",
            "limitmode": 1,
            "limitmaxerror": 0,
            "limiterrormsg": "VM braucht einen Admin",
        },
        {"channel": "Minuten seit letztem Fortschritt", "value": 0, "unit": "Custom", "customunit": "min"},
        {
            "channel": "Alarmversand fehlgeschlagen",
            "value": 3,
            "unit": "Count",
            "limitmode": 1,
            "limitmaxwarning": 0,
            "limitwarningmsg": "Teams-Alarm nicht zugestellt",
        },
    ]
    # key order inside a channel is part of the contract
    by_name = channels(result)
    assert list(by_name["Pläne angehalten"]) == [
        "channel", "value", "unit", "limitmode", "limitmaxerror", "limiterrormsg",
    ]
    assert list(by_name["Minuten seit letztem Fortschritt"]) == ["channel", "value", "unit", "customunit"]


def test_minutes_since_progress_only_for_running(store, clock):
    # RUNNING with an event 7 min 59 s ago -> floor = 7
    add_plan(store, "p-a", PlanState.RUNNING)
    store.append_event("p-a", "info", "x", at=NOW - timedelta(minutes=7, seconds=59))
    # RUNNING with an older event -> the maximum wins
    add_plan(store, "p-b", PlanState.RUNNING)
    store.append_event("p-b", "info", "x", at=NOW - timedelta(minutes=42, seconds=1))
    # not RUNNING: ignored however old
    add_plan(store, "p-c", PlanState.HALTED)
    store.append_event("p-c", "info", "x", at=NOW - timedelta(days=3))
    # RUNNING without any progress timestamp contributes 0
    add_plan(store, "p-d", PlanState.RUNNING)

    assert channels(status(store))["Minuten seit letztem Fortschritt"]["value"] == 42


def test_minutes_is_zero_without_running_plans_or_progress(store):
    add_plan(store, "p-c", PlanState.HALTED)
    store.append_event("p-c", "info", "x", at=NOW - timedelta(days=3))
    add_plan(store, "p-d", PlanState.RUNNING)  # RUNNING, last_progress_at is None
    assert channels(status(store))["Minuten seit letztem Fortschritt"]["value"] == 0


def test_minutes_never_negative(store):
    add_plan(store, "p-a", PlanState.RUNNING)
    store.append_event("p-a", "info", "x", at=NOW + timedelta(minutes=5))  # clock skew
    value = channels(status(store))["Minuten seit letztem Fortschritt"]["value"]
    assert value == 0 and isinstance(value, int)


def test_text_lists_open_plans(store):
    add_plan(store, "p-1", PlanState.RUNNING)
    add_plan(store, "p-2", PlanState.WAITING_FOR_CREDENTIALS)
    add_plan(store, "p-3", PlanState.DONE)
    add_plan(store, "p-4", PlanState.CANCELLED)
    add_plan(store, "p-5", PlanState.DRAFT)
    assert status(store)["prtg"]["text"] == (
        "Worker 1.2.3, Paketstand: 2026.12-1; p-1: läuft; p-2: wartet auf Zugangsdaten; p-5: Entwurf"
    )


def test_text_uses_german_labels_for_every_open_state(store):
    open_states = [s for s in PlanState if s not in (PlanState.DONE, PlanState.CANCELLED)]
    for state in open_states:
        add_plan(store, f"p-{state.value.lower()}", state)
    text = status(store)["prtg"]["text"]
    for state in open_states:
        assert f"p-{state.value.lower()}: {PLAN_STATE_LABELS[state]}" in text
        assert state.value not in text


def test_text_without_package_set_and_without_hash(store):
    text = status(store, package_set=None, version="1.#2")["prtg"]["text"]
    assert text == "Worker 1.2, Paketstand: keiner"
    assert "keiner" in status(store, package_set="")["prtg"]["text"]


def test_text_lists_open_plans_and_is_capped(store):
    for i in range(300):
        add_plan(store, f"plan-#{i:03d}-with-a-longer-identifier", PlanState.RUNNING)
    text = status(store)["prtg"]["text"]
    assert len(text) == 2000
    assert text.endswith("…")
    assert "#" not in text
    assert text.startswith("Worker 1.2.3, Paketstand: 2026.12-1; plan-000-with-a-longer-identifier: läuft")


def test_no_credentials_in_output(store, vault):
    plan = replace(make_plan(), plan_id="p-1")
    vault.put("p-1", "pve_token", "S3cr3t", "admin-a")
    store.save_plan(plan, PlanState.RUNNING)
    store.set_vm_state("p-1", "w1-vm1", VmState.NEEDS_ADMIN)
    store.append_event("p-1", "info", "token S3cr3t", actor="admin-a")
    dumped = json.dumps(status(store), ensure_ascii=False)
    assert "S3cr3t" not in dumped
    for forbidden in ("pve_token", "credential", "password", "token", "secret", "admin-a"):
        assert forbidden not in dumped.lower()


class BrokenStore:
    """Raises on one of the three reads; the message carries a secret that must not leak."""

    def __init__(self, fail_on: str) -> None:
        self.fail_on = fail_on

    def _maybe_fail(self, name: str) -> None:
        if name == self.fail_on:
            raise RuntimeError("disk exploded, token S3cr3t")

    def list_plans(self):
        self._maybe_fail("list_plans")
        return [("p-1", PlanState.RUNNING)]

    def vm_states(self, plan_id):
        self._maybe_fail("vm_states")
        return {}

    def last_progress_at(self, plan_id):
        self._maybe_fail("last_progress_at")
        return None


@pytest.mark.parametrize("fail_on", ["list_plans", "vm_states", "last_progress_at"])
def test_unreadable_store_reports_error(fail_on):
    result = prtg_status(BrokenStore(fail_on), "1.2.3", "2026.12-1", 0, NOW)
    assert result == {"prtg": {"error": 1, "text": "Zustandsspeicher nicht lesbar (RuntimeError)"}}
    assert "S3cr3t" not in json.dumps(result)


def test_closed_store_reports_error(store):
    store.close()
    result = status(store)
    assert result["prtg"]["error"] == 1
    assert result["prtg"]["text"].startswith("Zustandsspeicher nicht lesbar (")
    assert "result" not in result["prtg"]
