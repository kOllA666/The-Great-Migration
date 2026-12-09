"""Shared data model: customer profile, migration plan, maintenance window, validation."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class MigrationPath(StrEnum):
    COLD = "A"
    LIVE = "B"
    DELTA = "C"


class FailurePolicy(StrEnum):
    RESTART_SOURCE_AND_HALT = "restart_source_and_halt"
    HALT_AND_WAIT = "halt_and_wait"


class SourceKind(StrEnum):
    ESXI = "esxi"
    HYPERV = "hyperv"


@dataclass(frozen=True)
class SourceHost:
    kind: SourceKind
    host: str


@dataclass(frozen=True)
class NetworkMapping:
    source_network: str
    source_vlan: int | None
    bridge: str
    vlan_tag: int | None


@dataclass(frozen=True)
class CustomerProfile:
    customer_id: str
    name: str
    pve_host: str
    pve_fingerprint: str
    worker_host: str
    worker_fingerprint: str
    source_hosts: tuple[SourceHost, ...]
    network_map: tuple[NetworkMapping, ...]
    failure_policy: FailurePolicy


@dataclass(frozen=True)
class ServiceCheck:
    port: int  # TCP only in Teilprojekt 1


@dataclass(frozen=True)
class VmEntry:
    vm_key: str
    source: SourceHost
    source_vm_name: str
    path: MigrationPath
    target_node: str
    target_storage: str
    vmid: int
    service_checks: tuple[ServiceCheck, ...] = ()
    guest_credential_key: str | None = None


@dataclass(frozen=True)
class Wave:
    vms: tuple[VmEntry, ...]


class NonexistentLocalTime(ValueError):
    """The local wall-clock time does not exist (DST gap)."""


def _local_to_utc(local: datetime, tz_name: str) -> datetime:
    """Convert a naive local time to UTC. fold=0 for ambiguous times (first occurrence)."""
    tz = ZoneInfo(tz_name)
    aware = local.replace(tzinfo=tz, fold=0)
    utc = aware.astimezone(UTC)
    if utc.astimezone(tz).replace(tzinfo=None) != local:
        raise NonexistentLocalTime(
            f"Ortszeit {local.isoformat()} existiert in {tz_name} nicht (Zeitumstellung)"
        )
    return utc


@dataclass(frozen=True)
class MaintenanceWindow:
    start_local: datetime
    end_local: datetime
    tz: str = "Europe/Berlin"

    def start_utc(self) -> datetime:
        return _local_to_utc(self.start_local, self.tz)

    def end_utc(self) -> datetime:
        return _local_to_utc(self.end_local, self.tz)


@dataclass(frozen=True)
class MigrationPlan:
    plan_id: str
    customer_id: str
    waves: tuple[Wave, ...]
    window: MaintenanceWindow | None  # None = start immediately
    max_parallel: int
    package_set: str
    required_credentials: tuple[str, ...]


def started_in_current_window(plan: MigrationPlan, started_at: datetime | None) -> bool:
    """True iff the plan was started in its current window (a stale start from an earlier window does not count).

    Store.save_plan keeps started_at on a reschedule, so started_at alone cannot tell a resume from a fresh start.
    """
    if started_at is None:
        return False
    return plan.window is None or started_at >= plan.window.start_utc()


def validate_plan(plan: MigrationPlan) -> list[str]:
    """Return German error messages; an empty list means the plan is valid."""
    errors: list[str] = []

    if not plan.waves:
        errors.append("Der Plan braucht mindestens eine Welle.")
    if plan.max_parallel < 1:
        errors.append("Die Parallelität (max_parallel) muss mindestens 1 sein.")

    seen_keys: set[str] = set()
    seen_vmids: set[int] = set()
    reported_keys: set[str] = set()
    reported_vmids: set[int] = set()
    for number, wave in enumerate(plan.waves, start=1):
        if not wave.vms:
            errors.append(f"Welle {number} ist leer.")
        for vm in wave.vms:
            if vm.path is not MigrationPath.COLD:
                errors.append(
                    f"VM {vm.vm_key}: Pfad {vm.path.value} ist in Teilprojekt 1 nicht verfügbar "
                    "(nur Pfad A)."
                )
            if vm.vm_key in seen_keys and vm.vm_key not in reported_keys:
                errors.append(f"VM-Schlüssel {vm.vm_key} ist doppelt vergeben.")
                reported_keys.add(vm.vm_key)
            seen_keys.add(vm.vm_key)
            if vm.vmid in seen_vmids and vm.vmid not in reported_vmids:
                errors.append(f"VM-ID {vm.vmid} ist doppelt vergeben.")
                reported_vmids.add(vm.vmid)
            seen_vmids.add(vm.vmid)

    if plan.window is not None:
        errors.extend(_window_errors(plan.window))

    return errors


def _window_errors(window: MaintenanceWindow) -> list[str]:
    try:
        ZoneInfo(window.tz)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return [f"Zeitzone {window.tz!r} ist unbekannt."]
    # Checked before the conversion: an aware value would otherwise surface as "does not exist (DST)".
    if window.start_local.tzinfo is not None or window.end_local.tzinfo is not None:
        return ["Fensterzeiten müssen ohne Zeitzonen-Offset angegeben werden."]
    errors: list[str] = []
    start: datetime | None = None
    end: datetime | None = None
    try:
        start = window.start_utc()
    except NonexistentLocalTime:
        errors.append(
            f"Startzeit {window.start_local.isoformat()} existiert wegen der "
            "Zeitumstellung nicht."
        )
    try:
        end = window.end_utc()
    except NonexistentLocalTime:
        errors.append(
            f"Endzeit {window.end_local.isoformat()} existiert wegen der "
            "Zeitumstellung nicht."
        )
    if start is not None and end is not None and end <= start:
        errors.append("Das Ende des Wartungsfensters muss nach dem Start liegen.")
    return errors


def _source_to_dict(source: SourceHost) -> dict:
    return {"kind": source.kind.value, "host": source.host}


def _source_from_dict(data: dict) -> SourceHost:
    return SourceHost(kind=SourceKind(data["kind"]), host=data["host"])


def profile_to_dict(profile: CustomerProfile) -> dict:
    return {
        "customer_id": profile.customer_id,
        "name": profile.name,
        "pve_host": profile.pve_host,
        "pve_fingerprint": profile.pve_fingerprint,
        "worker_host": profile.worker_host,
        "worker_fingerprint": profile.worker_fingerprint,
        "source_hosts": [_source_to_dict(s) for s in profile.source_hosts],
        "network_map": [
            {
                "source_network": n.source_network,
                "source_vlan": n.source_vlan,
                "bridge": n.bridge,
                "vlan_tag": n.vlan_tag,
            }
            for n in profile.network_map
        ],
        "failure_policy": profile.failure_policy.value,
    }


def profile_from_dict(data: dict) -> CustomerProfile:
    return CustomerProfile(
        customer_id=data["customer_id"],
        name=data["name"],
        pve_host=data["pve_host"],
        pve_fingerprint=data["pve_fingerprint"],
        worker_host=data["worker_host"],
        worker_fingerprint=data["worker_fingerprint"],
        source_hosts=tuple(_source_from_dict(s) for s in data["source_hosts"]),
        network_map=tuple(
            NetworkMapping(
                source_network=n["source_network"],
                source_vlan=n["source_vlan"],
                bridge=n["bridge"],
                vlan_tag=n["vlan_tag"],
            )
            for n in data["network_map"]
        ),
        failure_policy=FailurePolicy(data["failure_policy"]),
    )


def _vm_to_dict(vm: VmEntry) -> dict:
    return {
        "vm_key": vm.vm_key,
        "source": _source_to_dict(vm.source),
        "source_vm_name": vm.source_vm_name,
        "path": vm.path.value,
        "target_node": vm.target_node,
        "target_storage": vm.target_storage,
        "vmid": vm.vmid,
        "service_checks": [{"port": c.port} for c in vm.service_checks],
        "guest_credential_key": vm.guest_credential_key,
    }


def _vm_from_dict(data: dict) -> VmEntry:
    return VmEntry(
        vm_key=data["vm_key"],
        source=_source_from_dict(data["source"]),
        source_vm_name=data["source_vm_name"],
        path=MigrationPath(data["path"]),
        target_node=data["target_node"],
        target_storage=data["target_storage"],
        vmid=data["vmid"],
        service_checks=tuple(ServiceCheck(port=c["port"]) for c in data["service_checks"]),
        guest_credential_key=data["guest_credential_key"],
    )


def plan_to_dict(plan: MigrationPlan) -> dict:
    window = None
    if plan.window is not None:
        window = {
            "start_local": plan.window.start_local.isoformat(),
            "end_local": plan.window.end_local.isoformat(),
            "tz": plan.window.tz,
        }
    return {
        "plan_id": plan.plan_id,
        "customer_id": plan.customer_id,
        "waves": [{"vms": [_vm_to_dict(vm) for vm in wave.vms]} for wave in plan.waves],
        "window": window,
        "max_parallel": plan.max_parallel,
        "package_set": plan.package_set,
        "required_credentials": list(plan.required_credentials),
    }


def plan_from_dict(data: dict) -> MigrationPlan:
    window = None
    if data["window"] is not None:
        w = data["window"]
        window = MaintenanceWindow(
            start_local=datetime.fromisoformat(w["start_local"]),
            end_local=datetime.fromisoformat(w["end_local"]),
            tz=w["tz"],
        )
    return MigrationPlan(
        plan_id=data["plan_id"],
        customer_id=data["customer_id"],
        waves=tuple(Wave(vms=tuple(_vm_from_dict(v) for v in w["vms"])) for w in data["waves"]),
        window=window,
        max_parallel=data["max_parallel"],
        package_set=data["package_set"],
        required_credentials=tuple(data["required_credentials"]),
    )
