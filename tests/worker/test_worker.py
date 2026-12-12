import http.client
import json
import logging
import re
import socket
import ssl
import threading
import time
from pathlib import Path

import pytest
from fakes import FakeRollback, FakeStep, fake_steps, make_plan, make_profile

import pmworker.worker as worker_module
from pmcore.models import plan_to_dict, profile_to_dict
from pmcore.states import StepName
from pmworker.admins import CONSOLE, CONSOLE_CODE_TTL, AdminRegistry
from pmworker.clock import SystemClock
from pmworker.engine import PlanEngine
from pmworker.scheduler import Scheduler
from pmworker.server import ApiServer
from pmworker.steps.base import StepOutcome
from pmworker.teams import TEAMS_URL_FILE, TeamsSink
from pmworker.tls import ensure_tls
from pmworker.vault import RedactingFilter
from pmworker.worker import Worker, WorkerConfig, main

SECRET = "S3cr3t-E2E-Value"
TEAMS_BROKEN_MESSAGE = "Teams-Adresse beschädigt, Teams-Alarme deaktiviert – Adresse neu setzen."


@pytest.fixture(autouse=True)
def fresh_recovery_flag():
    """recover_after_restart runs once per process; every test starts with the flag cleared."""
    worker_module.reset_recovery_flag_for_tests()
    yield
    worker_module.reset_recovery_flag_for_tests()


@pytest.fixture
def make_worker(tmp_path):
    started: list[Worker] = []

    def _make(data_dir: Path | None = None, tick_s: float = 0.05, **kwargs) -> Worker:
        config = WorkerConfig(data_dir=data_dir or tmp_path, host="127.0.0.1", port=0, tick_s=tick_s)
        worker = Worker(config, **kwargs)
        started.append(worker)
        return worker

    yield _make
    for worker in started:
        worker.stop()


class Client:
    """HTTPS client that trusts the worker's own certificate and keeps every response body it saw."""

    def __init__(self, worker: Worker, data_dir: Path) -> None:
        self.port = worker.port
        self.data_dir = data_dir
        self.context = ssl.create_default_context(cafile=str(data_dir / "worker.crt"))
        self.context.check_hostname = False  # verification stays on via cafile; the app pins the fingerprint
        self.bodies: list[bytes] = []

    def call(self, method: str, path: str, body=None, token: str | None = None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=5)
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
        self.bodies.append(raw)
        return response.status, (json.loads(raw) if raw else None)

    def enroll(self, name: str) -> str:
        registry = AdminRegistry(self.data_dir / "admins.sqlite", SystemClock())
        try:
            code, _expires = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
        finally:
            registry.close()
        status, body = self.call("POST", "/v1/enroll", {"code": code, "name": name})
        assert status == 201
        return body["token"]


def test_recover_runs_once_and_before_first_tick(tmp_path, monkeypatch, make_worker):
    calls: list[str] = []
    ticked = threading.Event()
    real_recover = worker_module.recover_after_restart

    def recording_recover(*args, **kwargs):
        calls.append("recover")
        return real_recover(*args, **kwargs)

    def recording_tick(self):
        if not ticked.is_set():
            try:
                socket.create_connection(("127.0.0.1", first.port), timeout=2).close()
                calls.append("api-bound")
            except (RuntimeError, OSError):
                calls.append("api-not-bound")
        calls.append("tick")
        ticked.set()
        return {}

    monkeypatch.setattr(worker_module, "recover_after_restart", recording_recover)
    monkeypatch.setattr(Scheduler, "tick", recording_tick)

    first = make_worker(tmp_path / "a")
    first.start()
    assert ticked.wait(5)
    assert calls[:3] == ["recover", "api-bound", "tick"]

    second = make_worker(tmp_path / "b")
    second.start()
    second.stop()
    first.stop()

    assert calls.count("recover") == 1


def test_restart_keeps_fingerprint(tmp_path, make_worker):
    first = make_worker()
    first.start()
    before = first.fingerprint
    first.stop()

    second = make_worker()
    second.start()
    assert second.fingerprint == before
    assert re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", before)


def test_enroll_code_cli_prints_code_and_fingerprint(tmp_path, capsys):
    ensure_tls(tmp_path)  # the pair is made by `serve`; enroll-code only reads it
    assert main(["enroll-code", "--data-dir", str(tmp_path)]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert re.fullmatch(r"Freischaltcode: [0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4} \(gültig bis \d\d:\d\d UTC\)", lines[0])
    assert lines[1] == f"Fingerabdruck des Workers: {ensure_tls(tmp_path).fingerprint}"


def test_fingerprint_cli_prints_fingerprint(tmp_path, capsys):
    ensure_tls(tmp_path)
    assert main(["fingerprint", "--data-dir", str(tmp_path)]) == 0

    assert capsys.readouterr().out.strip() == ensure_tls(tmp_path).fingerprint


def test_broken_tls_pair_exits_2_with_message(tmp_path, capsys):
    (tmp_path / "worker.crt").write_bytes(b"kein Zertifikat")  # key missing: a partial pair

    assert main(["serve", "--data-dir", str(tmp_path), "--port", "0"]) == 2

    err = capsys.readouterr().err
    assert "TLS-Schlüssel und Zertifikat" in err
    assert "Traceback" not in err
    assert not (tmp_path / "state.sqlite").exists()  # step 1 failed before the stores were opened


def test_enroll_code_with_broken_tls_pair_exits_2(tmp_path, capsys):
    (tmp_path / "worker.crt").write_bytes(b"kein Zertifikat")
    (tmp_path / "worker.key").write_bytes(b"kein Schluessel")

    assert main(["enroll-code", "--data-dir", str(tmp_path)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "TLS-Schlüssel und Zertifikat" in captured.err
    assert "Traceback" not in captured.err


def test_serve_stops_the_worker_after_the_shutdown_signal(tmp_path, monkeypatch):
    seen_filters: list[object] = []

    def wait():
        for handler in logging.getLogger().handlers:
            seen_filters.extend(handler.filters)

    monkeypatch.setattr(worker_module, "_wait_for_shutdown", wait)

    assert main(["serve", "--data-dir", str(tmp_path), "--host", "127.0.0.1", "--port", "0"]) == 0

    assert any(isinstance(f, RedactingFilter) for f in seen_filters)  # the stderr handler redacts
    alive = {t.name for t in threading.enumerate()}
    assert not alive & {"pmworker-api", "pmworker-scheduler", "teams-sink"}


def test_schedule_refused_without_steps(tmp_path, make_worker):
    worker = make_worker()
    worker.start()
    client = Client(worker, tmp_path)
    token = client.enroll("Mae")
    assert client.call("PUT", "/v1/profile", profile_to_dict(make_profile()), token)[0] == 204
    assert client.call("PUT", "/v1/plans/plan-1", plan_to_dict(make_plan()), token)[0] == 200

    status, body = client.call("POST", "/v1/plans/plan-1/schedule", None, token)

    assert status == 409
    assert "Migrationsschritte" in body["error"]


def test_stop_is_idempotent_and_runs_in_reverse_start_order(tmp_path, monkeypatch, make_worker):
    order: list[str] = []

    def spy(cls, method, label):
        real = getattr(cls, method)

        def wrapper(self, *args, **kwargs):
            order.append(label)
            return real(self, *args, **kwargs)

        monkeypatch.setattr(cls, method, wrapper)

    spy(ApiServer, "stop", "api")
    spy(TeamsSink, "stop", "teams")
    spy(worker_module.Store, "close", "store")
    spy(worker_module.AdminRegistry, "close", "registry")

    worker = make_worker()
    worker.start()
    port = worker.port
    worker.stop()
    worker.stop()

    assert order[:2] == ["api", "teams"]
    assert sorted(order[2:]) == ["registry", "store"]
    assert len(order) == 4  # the second stop() did nothing
    assert "pmworker-scheduler" not in {t.name for t in threading.enumerate()}
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_damaged_teams_address_is_logged_and_counted_as_alert_failure(tmp_path, caplog, make_worker):
    caplog.set_level(logging.DEBUG)
    (tmp_path / TEAMS_URL_FILE).write_text("http://insecure.example/hook?sig=Leaked-Sig", encoding="utf-8")
    worker = make_worker()

    worker.start()  # continues without Teams

    errors = [r for r in caplog.records if r.getMessage() == TEAMS_BROKEN_MESSAGE]
    assert len(errors) == 1
    assert errors[0].levelno == logging.ERROR
    assert errors[0].exc_info is None
    assert "Leaked-Sig" not in caplog.text
    client = Client(worker, tmp_path)
    token = client.enroll("Mae")
    assert client.call("GET", "/v1/settings/teams", None, token) == (200, {"configured": False})
    _, monitoring = client.call("POST", "/v1/settings/monitoring-token", None, token)
    status, prtg = client.call("GET", "/v1/monitoring/prtg", None, monitoring["token"])
    assert status == 200
    channels = {c["channel"]: c["value"] for c in prtg["prtg"]["result"]}
    assert channels["Alarmversand fehlgeschlagen"] == 1


class SecretNoteStep(FakeStep):
    """Persists the credential through the Store (step detail and data), as a careless real step might."""

    def run(self, ctx):
        super().run(ctx)
        return StepOutcome(ok=True, message=SECRET, data={"note": SECRET})


def test_end_to_end_with_fake_steps(tmp_path, caplog, make_worker):
    caplog.set_level(logging.DEBUG)

    def steps(vm):
        built = fake_steps()
        built[0] = SecretNoteStep(built[0].name, log_text=SECRET)  # logs and stores the credential
        return built

    worker = make_worker(step_factory=steps, rollback=FakeRollback())
    caplog.handler.addFilter(RedactingFilter(worker.vault))  # what `main serve` installs on its stderr handler
    worker.start()
    client = Client(worker, tmp_path)

    token = client.enroll("Mae")
    assert client.call("PUT", "/v1/profile", profile_to_dict(make_profile()), token)[0] == 204
    assert client.call("PUT", "/v1/plans/plan-1", plan_to_dict(make_plan(window=None)), token)[0] == 200
    assert client.call("PUT", "/v1/plans/plan-1/credentials", {"values": {"pve_token": SECRET}}, token)[0] == 200
    assert client.call("POST", "/v1/plans/plan-1/schedule", None, token) == (200, {"state": "SCHEDULED"})

    deadline = time.monotonic() + 10
    state = None
    while time.monotonic() < deadline:
        status, plan = client.call("GET", "/v1/plans/plan-1", None, token)
        assert status == 200
        state = plan["state"]
        if state == "DONE":
            break
        time.sleep(0.05)
    assert state == "DONE"
    assert {vm["state"] for vm in plan["vms"].values()} == {"DONE"}
    precheck = plan["vms"]["w1-vm1"]["steps"][StepName.PRECHECK.value]
    assert precheck["detail"] == "***" and precheck["data"] == {"note": "***"}  # stored, but redacted

    _, listed = client.call("GET", "/v1/plans/plan-1/events", None, token)
    actors = {e["kind"]: e["actor"] for e in listed["events"]}
    assert actors["plan_saved"] == actors["credentials_entered"] == actors["plan_scheduled"] == "Mae"

    worker.stop()  # closes the stores: their files are complete (WAL checkpointed) from here on
    assert "***" in caplog.text  # the step's log line did pass through, redacted
    assert SECRET not in caplog.text
    needle = SECRET.encode("utf-8")
    state_bytes = b"".join(
        (tmp_path / name).read_bytes() for name in ("state.sqlite", "state.sqlite-wal") if (tmp_path / name).exists()
    )
    assert b"***" in state_bytes  # the secret did reach the Store: only its redacted form was written
    assert needle not in state_bytes
    for name in ("admins.sqlite", "admins.sqlite-wal"):
        path = tmp_path / name
        if path.exists():
            assert needle not in path.read_bytes(), name
    assert not any(needle in body for body in client.bodies)
    assert needle not in json.dumps(listed).encode("utf-8")


def test_bind_failure_aborts_start_before_any_tick_and_cleans_up(tmp_path, monkeypatch, capsys):
    ticks: list[int] = []
    closed: list[str] = []
    monkeypatch.setattr(Scheduler, "tick", lambda self: ticks.append(1) or {})
    for cls, label in ((worker_module.Store, "store"), (worker_module.AdminRegistry, "registry")):
        real_close = cls.close
        monkeypatch.setattr(cls, "close", lambda self, real=real_close, label=label: (closed.append(label), real(self))[1])
    blocker = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows would otherwise let the server bind the same port
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    try:
        port = blocker.getsockname()[1]
        rc = main(["serve", "--data-dir", str(tmp_path), "--host", "127.0.0.1", "--port", str(port)])
    finally:
        blocker.close()

    err = capsys.readouterr().err
    assert rc == 2
    assert "Start fehlgeschlagen: " in err and "Traceback" not in err
    assert ticks == []  # nothing was handed off
    assert sorted(closed) == ["registry", "store"]
    alive = {t.name for t in threading.enumerate()}
    assert not {"pmworker-api", "pmworker-scheduler", "teams-sink"} & alive
    assert not any(name.startswith("plan-") for name in alive)


def test_keyboard_interrupt_during_start_returns_130_after_cleanup(tmp_path, monkeypatch, capsys):
    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(ApiServer, "start", interrupted)

    assert main(["serve", "--data-dir", str(tmp_path), "--host", "127.0.0.1", "--port", "0"]) == 130

    assert "Traceback" not in capsys.readouterr().err
    assert "teams-sink" not in {t.name for t in threading.enumerate()}


def test_scheduler_loop_survives_a_failing_tick_and_logs_only_the_type(tmp_path, monkeypatch, caplog, make_worker):
    caplog.set_level(logging.DEBUG)
    calls: list[int] = []
    second_tick = threading.Event()

    def flaky_tick(self):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom-detail-S3cr3t")
        second_tick.set()
        return {}

    monkeypatch.setattr(Scheduler, "tick", flaky_tick)
    worker = make_worker()
    worker.start()

    assert second_tick.wait(5)
    records = [r for r in caplog.records if r.getMessage() == "Zeitplaner-Durchlauf fehlgeschlagen (RuntimeError)"]
    assert len(records) == 1
    assert records[0].exc_info is None
    assert "boom-detail" not in caplog.text


def test_plan_runs_in_a_daemon_thread_named_after_the_plan(tmp_path, monkeypatch, make_worker):
    seen: list[tuple[str, bool]] = []
    ran = threading.Event()

    def fake_run(self, plan_id):
        current = threading.current_thread()
        seen.append((current.name, current.daemon))
        ran.set()

    monkeypatch.setattr(PlanEngine, "run", fake_run)
    worker = make_worker(step_factory=lambda vm: fake_steps(), rollback=FakeRollback())
    worker.start()
    client = Client(worker, tmp_path)
    token = client.enroll("Mae")
    client.call("PUT", "/v1/profile", profile_to_dict(make_profile()), token)
    client.call("PUT", "/v1/plans/plan-1", plan_to_dict(make_plan(window=None)), token)
    client.call("PUT", "/v1/plans/plan-1/credentials", {"values": {"pve_token": SECRET}}, token)
    client.call("POST", "/v1/plans/plan-1/schedule", None, token)

    assert ran.wait(5)
    assert seen == [("plan-plan-1", True)]


@pytest.mark.parametrize("command", ["fingerprint", "enroll-code"])
@pytest.mark.parametrize("missing", [("worker.crt",), ("worker.key",), ("worker.crt", "worker.key")])
def test_console_commands_do_not_create_a_key_pair(tmp_path, capsys, command, missing):
    ensure_tls(tmp_path)
    for name in missing:
        (tmp_path / name).unlink()
    before = sorted(p.name for p in tmp_path.iterdir())

    assert main([command, "--data-dir", str(tmp_path)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Kein Worker-Zertifikat in {tmp_path} – zuerst „serve“ starten.\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == before  # no key pair, no admins.sqlite
