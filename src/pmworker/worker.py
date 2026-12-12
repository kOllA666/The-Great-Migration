"""The worker process: wires store, vault, alerts, engine, scheduler and the HTTPS API into one unit.

``Worker.start`` follows a fixed order (spec ledger from plan 1): TLS, stores, Teams, alerts, then
``recover_after_restart`` exactly once, then the API, and the scheduler thread last. So no request and no tick can
see a plan that the restart recovery has not parked yet, and a port that is already in use aborts the start before
any plan is handed off. ``stop`` runs the same steps in reverse. Signal handling
belongs to ``main``, never to ``Worker``.

Nothing here logs credential values, tokens, enrollment codes (except the ``enroll-code`` output itself) or the
Teams URL. ``main serve`` puts a ``RedactingFilter`` on its log handler; the vault is public for that reason.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path

from pmcore.models import VmEntry
from pmworker import __version__
from pmworker.admins import CONSOLE, CONSOLE_CODE_TTL, AdminRegistry
from pmworker.alerts import AlertDispatcher
from pmworker.api import Api, admin_routes
from pmworker.api_routes import monitoring_routes, plan_routes, settings_routes
from pmworker.clock import Clock, SystemClock
from pmworker.commands import PlanCommands
from pmworker.engine import PlanEngine, recover_after_restart
from pmworker.health import prtg_status
from pmworker.profile_store import ProfileStore
from pmworker.scheduler import Scheduler
from pmworker.server import ApiServer
from pmworker.steps.base import RollbackActions, Step, StepContext
from pmworker.store import Store
from pmworker.teams import TEAMS_URL_FILE, TeamsSettings, TeamsSink
from pmworker.tls import CERT_NAME, KEY_NAME, TlsMaterial, ensure_tls
from pmworker.vault import CredentialVault, RedactingFilter

STATE_FILE = "state.sqlite"
ADMINS_FILE = "admins.sqlite"
PROFILE_FILE = "profile.json"

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_TEAMS_DAMAGED = "Teams-Adresse beschädigt, Teams-Alarme deaktiviert – Adresse neu setzen."
_NO_STEPS = "Migrationsschritte fehlen in dieser Version."
_SCHEDULER_JOIN_S = 10.0

# recover_after_restart parks plans because the RAM vault is empty after a restart: once per process, no more.
_recovery_lock = threading.Lock()
_recovery_done = False


def reset_recovery_flag_for_tests() -> None:
    """Test hook: lets the next ``Worker.start`` run ``recover_after_restart`` again."""
    global _recovery_done
    with _recovery_lock:
        _recovery_done = False


@dataclass(frozen=True)
class WorkerConfig:
    data_dir: Path
    host: str = "0.0.0.0"
    port: int = 8443
    tick_s: float = 15.0
    package_set: str | None = None


class _NoRollback:
    """Stands in when no rollback actions are given; it is only reachable after steps ran, which they cannot."""

    def stop_and_detach_new(self, ctx: StepContext) -> None:
        raise RuntimeError(_NO_STEPS)

    def start_source(self, ctx: StepContext) -> None:
        raise RuntimeError(_NO_STEPS)


def _no_steps(vm: VmEntry) -> Sequence[Step]:
    raise RuntimeError(_NO_STEPS)


class Worker:
    def __init__(
        self,
        config: WorkerConfig,
        step_factory: Callable[[VmEntry], Sequence[Step]] | None = None,
        rollback: RollbackActions | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._config = config
        self._step_factory = step_factory
        self._rollback: RollbackActions = rollback if rollback is not None else _NoRollback()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._vault = CredentialVault()
        self._log = logging.getLogger("pmworker.worker")
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._stopped = False
        self._material: TlsMaterial | None = None
        self._store: Store | None = None
        self._registry: AdminRegistry | None = None
        self._sink: TeamsSink | None = None
        self._server: ApiServer | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._scheduler_stop = threading.Event()
        self._port: int | None = None
        self._startup_alert_failures = 0  # added to the sink's count in the PRTG channel "Alarmversand fehlgeschlagen"

    # -- public ----------------------------------------------------------------

    @property
    def vault(self) -> CredentialVault:
        return self._vault

    @property
    def port(self) -> int:
        """The bound port (also for ``port=0``); only known once the worker has started."""
        if self._port is None:
            raise RuntimeError("Worker läuft nicht.")
        return self._port

    @property
    def fingerprint(self) -> str:
        if self._material is None:
            raise RuntimeError("Worker läuft nicht.")
        return self._material.fingerprint

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._started or self._stopped:
                raise RuntimeError("Worker lässt sich nur einmal starten.")
            self._started = True
            try:
                self._start()
            except BaseException:
                self._stop()
                raise

    def stop(self) -> None:
        """Reverse of the start order. Plan threads are daemons and are not waited for. Safe to call repeatedly."""
        with self._lifecycle_lock:
            self._stop()

    # -- start -----------------------------------------------------------------

    def _start(self) -> None:
        config = self._config
        vault = self._vault
        config.data_dir.mkdir(parents=True, exist_ok=True)
        self._material = ensure_tls(config.data_dir)  # 1
        self._store = store = Store(config.data_dir / STATE_FILE, redact=vault.redact, clock=self._clock)  # 2
        self._registry = registry = AdminRegistry(config.data_dir / ADMINS_FILE, self._clock)
        profiles = ProfileStore(config.data_dir / PROFILE_FILE)  # 3
        teams = TeamsSettings(config.data_dir / TEAMS_URL_FILE, vault)
        try:
            teams.load()
        except ValueError:
            # Neither the text of the error nor exc_info: the file holds the webhook secret.
            self._log.error(_TEAMS_DAMAGED)
            self._startup_alert_failures += 1
        self._sink = sink = TeamsSink(teams, logging.getLogger("pmworker.teams"))  # 4
        sink.start()
        alerts = AlertDispatcher([sink], vault.redact, self._log)  # 5

        engine_log = logging.getLogger("pmworker.engine")
        engine = PlanEngine(
            store, vault, alerts,
            self._step_factory if self._step_factory is not None else _no_steps,
            self._rollback, profiles.lookup, self._clock, engine_log,
        )
        scheduler = Scheduler(
            store, vault, alerts, self._clock, lambda plan_id: self._start_plan(engine, plan_id),
            log=logging.getLogger("pmworker.scheduler"),
        )
        commands = PlanCommands(
            store, vault, profiles, scheduler.forget, lambda plan_id: self._start_plan(engine, plan_id),
            logging.getLogger("pmworker.commands"), steps_available=self._step_factory is not None,
            clock=self._clock,
        )
        routes = [
            *admin_routes(registry, __version__),
            *plan_routes(commands, store, vault, profiles),
            *settings_routes(teams, sink),
            *monitoring_routes(lambda: self._health(store, sink)),
        ]
        api = Api(routes, registry, logging.getLogger("pmworker.api"))

        _recover_once(store, alerts, engine_log)  # 6

        # The API is bound before the first tick: a bind failure (port in use) aborts before any plan is handed off.
        self._server = ApiServer(api, self._material, config.host, config.port, logging.getLogger("pmworker.server"))
        self._port = self._server.start()  # 7

        self._scheduler_thread = threading.Thread(  # 8
            target=self._scheduler_loop, args=(scheduler,), name="pmworker-scheduler", daemon=True
        )
        self._scheduler_thread.start()
        self._log.info("Worker läuft auf %s:%d, Fingerabdruck %s", config.host, self._port, self._material.fingerprint)

    def _health(self, store: Store, sink: TeamsSink) -> dict:
        return prtg_status(
            store, __version__, self._config.package_set, sink.failures + self._startup_alert_failures,
            self._clock.now(),
        )

    @staticmethod
    def _start_plan(engine: PlanEngine, plan_id: str) -> None:
        threading.Thread(target=engine.run, args=(plan_id,), name=f"plan-{plan_id}", daemon=True).start()

    def _scheduler_loop(self, scheduler: Scheduler) -> None:
        while not self._scheduler_stop.is_set():
            try:
                scheduler.tick()
            except Exception as exc:  # noqa: BLE001 - tick() should not raise; the thread must survive anyway
                self._log.error("Zeitplaner-Durchlauf fehlgeschlagen (%s)", type(exc).__name__)
            self._scheduler_stop.wait(self._config.tick_s)

    # -- stop ------------------------------------------------------------------

    def _stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        server, self._server = self._server, None
        if server is not None:
            server.stop()
        self._scheduler_stop.set()
        thread, self._scheduler_thread = self._scheduler_thread, None
        if thread is not None:
            thread.join(_SCHEDULER_JOIN_S)
        sink, self._sink = self._sink, None
        if sink is not None:
            sink.stop()
        for closable in (self._store, self._registry):
            if closable is not None:
                closable.close()


def _recover_once(store: Store, alerts: AlertDispatcher, log: logging.Logger) -> None:
    global _recovery_done
    with _recovery_lock:
        if _recovery_done:
            return
        _recovery_done = True
        recover_after_restart(store, alerts, log)


# -- command line --------------------------------------------------------------


def _wait_for_shutdown() -> None:
    """Block until SIGINT or SIGTERM (or KeyboardInterrupt); the previous signal handlers are restored."""
    stop = threading.Event()
    signals = [signal.SIGINT, signal.SIGTERM]
    previous = {sig: signal.signal(sig, lambda signum, frame: stop.set()) for sig in signals}
    try:
        while not stop.wait(0.5):  # a timeout keeps the wait interruptible on Windows
            pass
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _serve(args: argparse.Namespace) -> int:
    worker = Worker(WorkerConfig(data_dir=Path(args.data_dir), host=args.host, port=args.port))
    handler = logging.StreamHandler(sys.stderr)  # journald collects stderr
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    handler.addFilter(RedactingFilter(worker.vault))
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        try:
            worker.start()  # cleans up after itself if it fails
        except KeyboardInterrupt:
            print("Start abgebrochen.", file=sys.stderr)
            return 130
        except Exception as exc:  # noqa: BLE001 - reported as one line, without traceback
            return _fail("Start fehlgeschlagen", exc, worker.vault.redact)
        try:
            _wait_for_shutdown()
        finally:
            worker.stop()
        return 0
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)


def _enroll_code(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    try:
        material = _existing_tls(data_dir)
        registry = AdminRegistry(data_dir / ADMINS_FILE, SystemClock())
        try:
            code, expires_at = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
        finally:
            registry.close()
    except _NoCertificate as exc:
        print(exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        return _fail("Freischaltcode nicht erzeugt", exc)
    print(f"Freischaltcode: {code} (gültig bis {expires_at.astimezone(UTC):%H:%M} UTC)")
    print(f"Fingerabdruck des Workers: {material.fingerprint}")
    return 0


def _fingerprint(args: argparse.Namespace) -> int:
    try:
        material = _existing_tls(Path(args.data_dir))
    except _NoCertificate as exc:
        print(exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        return _fail("Fingerabdruck nicht gelesen", exc)
    print(material.fingerprint)
    return 0


class _NoCertificate(Exception):
    """The console commands only read the worker's key pair; ``serve`` makes it."""


def _existing_tls(data_dir: Path) -> TlsMaterial:
    """The worker's TLS material; never creates a key pair (a console command must not change the fingerprint)."""
    if not (data_dir / CERT_NAME).exists() or not (data_dir / KEY_NAME).exists():
        raise _NoCertificate(f"Kein Worker-Zertifikat in {data_dir} – zuerst „serve“ starten.")
    return ensure_tls(data_dir)  # both files exist: validates the pair, creates nothing


def _fail(what: str, exc: Exception, redact: Callable[[str], str] = lambda text: text) -> int:
    """One line on stderr, no traceback; the exception text is redacted."""
    try:
        detail = redact(str(exc))
    except Exception:  # noqa: BLE001
        detail = "(Details unterdrückt)"
    print(f"{what}: {type(exc).__name__}: {detail}", file=sys.stderr)
    return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pmworker", description="Proxmox-Migrator-Worker")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Worker starten (HTTPS-API und Zeitplaner)")
    serve.add_argument("--data-dir", required=True)
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8443)
    serve.set_defaults(run=_serve)
    enroll = sub.add_parser("enroll-code", help="Freischaltcode für die erste Steuer-App ausgeben")
    enroll.add_argument("--data-dir", required=True)
    enroll.set_defaults(run=_enroll_code)
    fingerprint = sub.add_parser("fingerprint", help="Fingerabdruck des Worker-Zertifikats ausgeben")
    fingerprint.add_argument("--data-dir", required=True)
    fingerprint.set_defaults(run=_fingerprint)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:  # argparse already printed usage or help
        return exc.code if isinstance(exc.code, int) else 2
    return args.run(args)
