"""Worker health in the native PRTG JSON format (sensor "HTTP Data Advanced").

The channel set is fixed: PRTG never removes channels and applies limits only when a channel is first created.
Only plan ids, states, VM states and timestamps are read, so no credential can reach the output.
"""
from __future__ import annotations

from datetime import datetime

from pmcore.states import PLAN_STATE_LABELS, PlanState, VmState
from pmworker.store import Store

_TEXT_LIMIT = 2000  # PRTG cuts the message text at 2000 characters
_CLOSED = (PlanState.DONE, PlanState.CANCELLED)
_NEEDS_ADMIN = (VmState.FAILED, VmState.NEEDS_ADMIN)


def _count(name: str, value: int) -> dict:
    return {"channel": name, "value": value, "unit": "Count"}


def _warn(name: str, value: int, message: str) -> dict:
    return {**_count(name, value), "limitmode": 1, "limitmaxwarning": 0, "limitwarningmsg": message}


def _error(name: str, value: int, message: str) -> dict:
    return {**_count(name, value), "limitmode": 1, "limitmaxerror": 0, "limiterrormsg": message}


def _cap(text: str) -> str:
    text = text.replace("#", "")  # PRTG truncates the text at "#"
    return text if len(text) <= _TEXT_LIMIT else text[: _TEXT_LIMIT - 1] + "…"


def prtg_status(store: Store, version: str, package_set: str | None, teams_failures: int, now: datetime) -> dict:
    try:
        plans = store.list_plans()
        counts = {state: 0 for state in PlanState}
        admin_vms = 0
        minutes = 0
        parts = [f"Worker {version}, Paketstand: {package_set or 'keiner'}"]
        for plan_id, state in plans:
            counts[state] += 1
            if state in _CLOSED:
                continue
            parts.append(f"; {plan_id}: {PLAN_STATE_LABELS[state]}")
            admin_vms += sum(1 for vm in store.vm_states(plan_id).values() if vm in _NEEDS_ADMIN)
            if state is PlanState.RUNNING:
                last = store.last_progress_at(plan_id)
                if last is not None:
                    minutes = max(minutes, int((now - last).total_seconds() // 60))
        result = [
            _count("Pläne laufend", counts[PlanState.RUNNING]),
            _warn("Pläne wartend auf Zugangsdaten", counts[PlanState.WAITING_FOR_CREDENTIALS], "Plan wartet auf Zugangsdaten"),
            _error("Pläne angehalten", counts[PlanState.HALTED] + counts[PlanState.PAUSED_WINDOW_END], "Plan angehalten"),
            _error("Start verpasst", counts[PlanState.START_MISSED], "Start verpasst"),
            _error("VMs mit Admin-Bedarf", admin_vms, "VM braucht einen Admin"),
            {**_count("Minuten seit letztem Fortschritt", max(minutes, 0)), "unit": "Custom", "customunit": "min"},
            _warn("Alarmversand fehlgeschlagen", teams_failures, "Teams-Alarm nicht zugestellt"),
        ]
        return {"prtg": {"result": result, "text": _cap("".join(parts))}}
    except Exception as exc:  # noqa: BLE001 - any read failure becomes the PRTG error form, without the message
        return {"prtg": {"error": 1, "text": f"Zustandsspeicher nicht lesbar ({type(exc).__name__})"}}
