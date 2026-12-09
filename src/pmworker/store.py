"""Durable worker state in SQLite: plans, VM/step states and an event log.

Free text (step detail, event message, step data) is passed through ``redact`` before it is written.
All timestamps come from the injected clock. One connection is shared by all threads; every access is
serialized by a lock.
"""

import json
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pmcore.models import MigrationPlan, plan_from_dict, plan_to_dict
from pmcore.states import PlanState, StepName, StepStatus, VmState
from pmworker.clock import Clock, SystemClock

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    plan_json TEXT NOT NULL,
    state TEXT NOT NULL,
    started_at TEXT
);
CREATE TABLE IF NOT EXISTS vm_states (
    plan_id TEXT NOT NULL REFERENCES plans(plan_id),
    vm_key TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (plan_id, vm_key)
);
CREATE TABLE IF NOT EXISTS steps (
    plan_id TEXT NOT NULL REFERENCES plans(plan_id),
    vm_key TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL,
    needs_rework INTEGER NOT NULL DEFAULT 0,
    data_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NULL,
    finished_at TEXT NULL,
    PRIMARY KEY (plan_id, vm_key, step)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL REFERENCES plans(plan_id),
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    actor TEXT
);
"""


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: str
    message: str
    actor: str | None


@dataclass(frozen=True)
class StepRecord:
    status: StepStatus
    detail: str
    needs_rework: bool
    data: dict[str, Any] = field(hash=False)
    started_at: datetime | None
    finished_at: datetime | None


_END_STATUSES = frozenset({StepStatus.DONE, StepStatus.FAILED, StepStatus.TIMED_OUT})


def _to_iso(at: datetime) -> str:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Zeitstempel müssen zeitzonenbehaftet (aware) sein.")
    return at.astimezone(UTC).isoformat()


def _from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


def _from_iso_or_none(text: str | None) -> datetime | None:
    return None if text is None else _from_iso(text)


def _redact_json_value(value: Any, redact: Callable[[str], str]) -> Any:
    """Redact every string (keys too) before JSON encoding.

    A secret containing a quote or a backslash is escaped by json.dumps and would no longer match on the JSON text.
    A number, bool or null whose JSON form contains a secret becomes the redacted string: otherwise the pass over
    the whole JSON text would replace it in place and leave invalid JSON (e.g. ``{"vmid": ***}``).
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact(str(k)): _redact_json_value(v, redact) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_json_value(v, redact) for v in value]
    encoded = json.dumps(value)
    redacted = redact(encoded)
    return value if redacted == encoded else redacted


class Store:
    def __init__(
        self, path: Path, redact: Callable[[str], str] = lambda s: s, clock: Clock | None = None
    ) -> None:
        self._redact = redact
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            with self._conn:
                self._conn.executescript(_SCHEMA)
                row = self._conn.execute("SELECT version FROM schema_version").fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
                    )
                elif row[0] != SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Unbekannte Schema-Version {row[0]} in {path} "
                        f"(erwartet: {SCHEMA_VERSION})."
                    )
        except BaseException:
            self._conn.close()
            raise

    # -- helpers -------------------------------------------------------------

    def _write(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._conn:
            return self._conn.execute(sql, params).rowcount

    def _read_one(self, sql: str, params: tuple = ()) -> tuple | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def _plan_row(self, plan_id: str, column: str) -> tuple:
        row = self._read_one(f"SELECT {column} FROM plans WHERE plan_id = ?", (plan_id,))
        if row is None:
            raise KeyError(f"Unbekannter Plan: {plan_id}")
        return row

    # -- plans ---------------------------------------------------------------

    def save_plan(self, plan: MigrationPlan, state: PlanState) -> None:
        """Insert or replace the plan; start time, VM states, steps and events are kept."""
        self._write(
            "INSERT INTO plans (plan_id, plan_json, state) VALUES (?, ?, ?) "
            "ON CONFLICT(plan_id) DO UPDATE SET plan_json = excluded.plan_json, "
            "state = excluded.state",
            (plan.plan_id, json.dumps(plan_to_dict(plan)), state.value),
        )

    def load_plan(self, plan_id: str) -> MigrationPlan:
        return plan_from_dict(json.loads(self._plan_row(plan_id, "plan_json")[0]))

    def plan_state(self, plan_id: str) -> PlanState:
        return PlanState(self._plan_row(plan_id, "state")[0])

    def set_plan_state(self, plan_id: str, state: PlanState) -> None:
        if self._write("UPDATE plans SET state = ? WHERE plan_id = ?", (state.value, plan_id)) == 0:
            raise KeyError(f"Unbekannter Plan: {plan_id}")

    def list_plans(self) -> list[tuple[str, PlanState]]:
        with self._lock:
            rows = self._conn.execute("SELECT plan_id, state FROM plans ORDER BY plan_id").fetchall()
        return [(plan_id, PlanState(state)) for plan_id, state in rows]

    def mark_started(self, plan_id: str, at: datetime) -> None:
        iso = _to_iso(at)
        if self._write("UPDATE plans SET started_at = ? WHERE plan_id = ?", (iso, plan_id)) == 0:
            raise KeyError(f"Unbekannter Plan: {plan_id}")

    def started_at(self, plan_id: str) -> datetime | None:
        value = self._plan_row(plan_id, "started_at")[0]
        return None if value is None else _from_iso(value)

    # -- VMs and steps -------------------------------------------------------

    def set_vm_state(self, plan_id: str, vm_key: str, state: VmState) -> None:
        self._write(
            "INSERT INTO vm_states (plan_id, vm_key, state) VALUES (?, ?, ?) "
            "ON CONFLICT(plan_id, vm_key) DO UPDATE SET state = excluded.state",
            (plan_id, vm_key, state.value),
        )

    def vm_state(self, plan_id: str, vm_key: str) -> VmState:
        row = self._read_one(
            "SELECT state FROM vm_states WHERE plan_id = ? AND vm_key = ?", (plan_id, vm_key)
        )
        return VmState.PENDING if row is None else VmState(row[0])

    def set_step(
        self,
        plan_id: str,
        vm_key: str,
        step: StepName,
        status: StepStatus,
        detail: str = "",
        *,
        needs_rework: bool | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Upsert the step. ``needs_rework``/``data`` None means: leave the stored value unchanged.

        ``data`` must be JSON-serializable; it is redacted (every value, then the whole JSON text) before it is
        written. The second pass catches a secret that spans JSON tokens (e.g. ``a", "b``); if it leaves invalid
        JSON, nothing is written and ValueError is raised (fail loud: no secret on disk, no unreadable step data).
        ``started_at`` is set on the first change to RUNNING, ``finished_at`` on every end status.
        """
        now = _to_iso(self._clock.now())
        rework = None if needs_rework is None else int(needs_rework)
        data_json = None
        if data is not None:
            data_json = self._redact(json.dumps(_redact_json_value(data, self._redact), ensure_ascii=False))
            try:
                json.loads(data_json)
            except ValueError:
                # The message must not contain the data: it may hold the very secret that broke the JSON.
                raise ValueError(
                    f"Schrittdaten für {vm_key}/{step.value} nicht gespeichert: ein Geheimnis überspannt "
                    "JSON-Feldgrenzen, die Schwärzung ergäbe ungültiges JSON."
                ) from None
        started = now if status == StepStatus.RUNNING else None
        finished = now if status in _END_STATUSES else None
        self._write(
            "INSERT INTO steps (plan_id, vm_key, step, status, detail, needs_rework, data_json, started_at, "
            "finished_at) VALUES (?, ?, ?, ?, ?, COALESCE(?, 0), COALESCE(?, '{}'), ?, ?) "
            "ON CONFLICT(plan_id, vm_key, step) DO UPDATE SET status = excluded.status, "
            "detail = excluded.detail, "
            "needs_rework = COALESCE(?, steps.needs_rework), "
            "data_json = COALESCE(?, steps.data_json), "
            "started_at = COALESCE(steps.started_at, excluded.started_at), "
            "finished_at = COALESCE(excluded.finished_at, steps.finished_at)",
            (
                plan_id, vm_key, step.value, status.value, self._redact(detail), rework, data_json, started, finished,
                rework, data_json,
            ),
        )

    def step_record(self, plan_id: str, vm_key: str, step: StepName) -> StepRecord:
        """The stored step; a step never written is PENDING with empty values."""
        row = self._read_one(
            "SELECT status, detail, needs_rework, data_json, started_at, finished_at FROM steps "
            "WHERE plan_id = ? AND vm_key = ? AND step = ?",
            (plan_id, vm_key, step.value),
        )
        if row is None:
            return StepRecord(StepStatus.PENDING, "", False, {}, None, None)
        status, detail, rework, data_json, started_at, finished_at = row
        return StepRecord(
            StepStatus(status), detail, bool(rework), json.loads(data_json),
            _from_iso_or_none(started_at), _from_iso_or_none(finished_at),
        )

    def step_status(self, plan_id: str, vm_key: str, step: StepName) -> StepStatus:
        row = self._read_one(
            "SELECT status FROM steps WHERE plan_id = ? AND vm_key = ? AND step = ?",
            (plan_id, vm_key, step.value),
        )
        return StepStatus.PENDING if row is None else StepStatus(row[0])

    # -- events --------------------------------------------------------------

    def append_event(
        self,
        plan_id: str,
        kind: str,
        message: str,
        actor: str | None = None,
        at: datetime | None = None,
    ) -> None:
        stamp = _to_iso(at if at is not None else self._clock.now())
        self._write(
            "INSERT INTO events (plan_id, at, kind, message, actor) VALUES (?, ?, ?, ?, ?)",
            (plan_id, stamp, kind, self._redact(message), actor),
        )

    def events(self, plan_id: str) -> list[Event]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, kind, message, actor FROM events WHERE plan_id = ? ORDER BY id",
                (plan_id,),
            ).fetchall()
        return [Event(_from_iso(at), kind, message, actor) for at, kind, message, actor in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
