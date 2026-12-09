"""Shared test factories. Extend, do not replace."""

import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pmcore.models import (
    CustomerProfile,
    FailurePolicy,
    MaintenanceWindow,
    MigrationPath,
    MigrationPlan,
    NetworkMapping,
    ServiceCheck,
    SourceHost,
    SourceKind,
    VmEntry,
    Wave,
)
from pmcore.states import StepName
from pmworker.alerts import Alert, AlertEvent
from pmworker.steps.base import PATH_A_ORDER, ProbeResult, StepContext, StepOutcome

_DEFAULT_WINDOW_START = "2027-01-09T22:00"
HANG_LIMIT_S = 30.0  # upper bound for every wait in the fakes: a test fails instead of hanging


def make_profile(
    failure_policy: FailurePolicy = FailurePolicy.HALT_AND_WAIT,
) -> CustomerProfile:
    return CustomerProfile(
        customer_id="kunde-1",
        name="Kunde 1 GmbH",
        pve_host="pve.kunde1.example",
        pve_fingerprint="AA:BB:CC:DD",
        worker_host="worker.kunde1.example",
        worker_fingerprint="11:22:33:44",
        source_hosts=(SourceHost(kind=SourceKind.ESXI, host="esxi1.kunde1.example"),),
        network_map=(
            NetworkMapping(
                source_network="VM Network",
                source_vlan=None,
                bridge="vmbr0",
                vlan_tag=None,
            ),
            NetworkMapping(
                source_network="DMZ",
                source_vlan=20,
                bridge="vmbr1",
                vlan_tag=20,
            ),
        ),
        failure_policy=failure_policy,
    )


def _make_window(
    window_start: str | None, window_end: str | None, window_minutes: int | None
) -> MaintenanceWindow | None:
    if window_start is None and window_end is None and window_minutes is None:
        return None
    start = datetime.fromisoformat(window_start or _DEFAULT_WINDOW_START)
    if window_end is not None:
        end = datetime.fromisoformat(window_end)
    elif window_minutes is not None:
        end = start + timedelta(minutes=window_minutes)
    else:
        end = start + timedelta(hours=8)
    return MaintenanceWindow(start_local=start, end_local=end)


def make_plan(
    waves: int | tuple[Wave, ...] = 1,
    vms_per_wave: int = 1,
    path: MigrationPath = MigrationPath.COLD,
    max_parallel: int = 2,
    window: MaintenanceWindow | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
    window_minutes: int | None = None,
    duplicate_vm: bool = False,
) -> MigrationPlan:
    source = SourceHost(kind=SourceKind.ESXI, host="esxi1.kunde1.example")

    def vm(wave_no: int, nr: int, vmid: int) -> VmEntry:
        return VmEntry(
            vm_key=f"w{wave_no}-vm{nr}",
            source=source,
            source_vm_name=f"srv-w{wave_no}-{nr}",
            path=path,
            target_node="pve1",
            target_storage="local-lvm",
            vmid=vmid,
            service_checks=(ServiceCheck(port=22),),
            guest_credential_key=None,
        )

    if isinstance(waves, int):
        built: list[Wave] = []
        vmid = 9001
        for wave_no in range(1, waves + 1):
            entries = []
            for nr in range(1, vms_per_wave + 1):
                entries.append(vm(wave_no, nr, vmid))
                vmid += 1
            built.append(Wave(vms=tuple(entries)))
        wave_tuple = tuple(built)
    else:
        wave_tuple = waves

    if duplicate_vm:
        first = wave_tuple[0]
        wave_tuple = (Wave(vms=first.vms + (vm(1, 1, 9001),)),) + wave_tuple[1:]

    if window is None:
        window = _make_window(window_start, window_end, window_minutes)

    return MigrationPlan(
        plan_id="plan-1",
        customer_id="kunde-1",
        waves=wave_tuple,
        window=window,
        max_parallel=max_parallel,
        package_set="2026.12-1",
        required_credentials=("pve_token",),
    )


class RecordingSink:
    """Alert sink that records every alert it receives (thread-safe append)."""

    def __init__(self) -> None:
        self.alerts: list[Alert] = []
        self._lock = threading.Lock()

    def send(self, alert: Alert) -> None:
        with self._lock:
            self.alerts.append(alert)

    def events(self) -> list[AlertEvent]:
        with self._lock:
            return [a.event for a in self.alerts]


class FakeClock:
    """Controllable UTC clock; now() is safe for concurrent reads."""

    def __init__(self, start: datetime) -> None:
        if start.tzinfo is None or start.utcoffset() is None:
            raise ValueError("FakeClock start must be timezone-aware")
        self._now = start.astimezone(UTC)
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def advance(self, td: timedelta) -> None:
        with self._lock:
            self._now += td

    def set_utc(self, iso: str) -> None:
        """Set the time from a naive ISO string interpreted as UTC."""
        value = datetime.fromisoformat(iso).replace(tzinfo=UTC)
        with self._lock:
            self._now = value

    def set_local(self, iso: str, tz: str = "Europe/Berlin") -> None:
        """Set the time from a naive local ISO string (zoneinfo, fold=0), stored as UTC."""
        local = datetime.fromisoformat(iso).replace(tzinfo=ZoneInfo(tz), fold=0)
        with self._lock:
            self._now = local.astimezone(UTC)


class FakeStep:
    """Scriptable step. Plain mutable object: tests may change timeout_s/probe_result later."""

    def __init__(
        self,
        name: StepName,
        behavior: Literal["ok", "fail", "raise", "hang", "rework"] = "ok",
        probe_result: ProbeResult = ProbeResult.NOT_DONE,
        timeout_s: float = 1.0,
        log_text: str = "",
    ) -> None:
        self.name = name
        self.behavior = behavior
        self.probe_result = probe_result
        self.timeout_s = timeout_s
        self.log_text = log_text
        self.runs = 0
        self.probes = 0

    def probe(self, ctx: StepContext) -> ProbeResult:
        self.probes += 1
        return self.probe_result

    def run(self, ctx: StepContext) -> StepOutcome:
        self.runs += 1
        if self.log_text:
            ctx.log.info(self.log_text)
        if self.behavior == "ok":
            return StepOutcome(ok=True)
        if self.behavior == "rework":
            return StepOutcome(ok=True, needs_rework=True)
        if self.behavior == "fail":
            return StepOutcome(ok=False, message=f"{self.name}: fehlgeschlagen. {self.log_text}")
        if self.behavior == "raise":
            raise RuntimeError(f"{self.name}: {self.log_text}")
        if self.behavior == "hang":
            # Bounded (I8): a pipeline that never sets cancel makes the test fail instead of hang.
            if not ctx.cancel.wait(HANG_LIMIT_S):
                raise AssertionError(f"{self.name}: cancel wurde nie gesetzt")
            return StepOutcome(ok=False, message=f"{self.name}: abgebrochen. {self.log_text}")
        raise ValueError(f"unknown behavior: {self.behavior!r}")


class FakeRollback:
    """Records rollback calls; with fail=True each call is recorded, then raises."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def _record(self, name: str) -> None:
        self.calls.append(name)
        if self.fail:
            raise RuntimeError(f"Rollback fehlgeschlagen: {name}")

    def stop_and_detach_new(self, ctx: StepContext) -> None:
        self._record("stop_and_detach_new")

    def start_source(self, ctx: StepContext) -> None:
        self._record("start_source")


def fake_steps(**behaviors: str) -> list[FakeStep]:
    """Fresh FakeSteps in PATH_A_ORDER; keys are StepName member names, e.g. TRANSFER="fail"."""
    unknown = set(behaviors) - set(StepName.__members__)
    if unknown:
        raise ValueError(f"unknown step name(s): {sorted(unknown)}")
    return [FakeStep(name, behaviors.get(name.name, "ok")) for name in PATH_A_ORDER]  # type: ignore[arg-type]


class StubbornStep(FakeStep):
    """Ignores ctx.cancel in run() (or probe() with where="probe") until the test sets ``release``.

    Bounded: it gives up after ``hold_s``. Tests set ``release`` in a finally block and then wait for ``finished``,
    so no step thread outlives the test.
    """

    def __init__(
        self,
        name: StepName,
        timeout_s: float = 0.2,
        where: Literal["run", "probe"] = "run",
        hold_s: float = 5.0,
    ) -> None:
        super().__init__(name, "ok", timeout_s=timeout_s)
        self.where = where
        self.hold_s = hold_s
        self.release = threading.Event()
        self.finished = threading.Event()

    def _hold(self) -> None:
        try:
            self.release.wait(self.hold_s)
        finally:
            self.finished.set()

    def probe(self, ctx: StepContext) -> ProbeResult:
        if self.where != "probe":
            return super().probe(ctx)
        self.probes += 1
        self._hold()
        return ProbeResult.DONE

    def run(self, ctx: StepContext) -> StepOutcome:
        if self.where != "run":
            return super().run(ctx)
        self.runs += 1
        self._hold()
        return StepOutcome(ok=True)


class HangingRollback(FakeRollback):
    """Records calls; the action named in ``hang`` blocks (ignoring cancel) until ``release`` or ``hold_s``."""

    def __init__(self, hang: str = "stop_and_detach_new", hold_s: float = 5.0) -> None:
        super().__init__()
        self.hang = hang
        self.hold_s = hold_s
        self.release = threading.Event()
        self.finished = threading.Event()

    def _record(self, name: str) -> None:
        self.calls.append(name)
        if name == self.hang:
            try:
                self.release.wait(self.hold_s)
            finally:
                self.finished.set()


class FlakyStore:
    """Wraps a real Store; a method armed with fail_once() raises once (R42 tests), everything else delegates."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._armed: dict[str, tuple[Callable[..., bool], Exception]] = {}
        self.failures: list[str] = []

    def fail_once(
        self,
        method: str,
        when: Callable[..., bool] = lambda *args, **kwargs: True,
        exc: Exception | None = None,
    ) -> None:
        self._armed[method] = (when, exc if exc is not None else sqlite3.OperationalError("database is locked"))

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._store, name)
        if name not in self._armed or not callable(attr):
            return attr

        def maybe_fail(*args: Any, **kwargs: Any) -> Any:
            armed = self._armed.get(name)
            if armed is not None and armed[0](*args, **kwargs):
                del self._armed[name]
                self.failures.append(name)
                raise armed[1]
            return attr(*args, **kwargs)

        return maybe_fail
