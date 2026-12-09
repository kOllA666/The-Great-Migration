# Plan 1 – Worker-Kern (Ablauf-Engine) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Den Kern des Workers bauen: Datenmodelle, dauerhafte Zustandsablage, Zugangsdaten-Tresor im RAM, Alarm-Schnittstelle, Schritt-Vertrag, Pipeline pro VM, Wellen-Engine und Zeitplaner. Alles wird mit Fake-Schritten vollständig getestet, ohne Proxmox, ESXi oder Hyper-V.

**Architecture:** Ein Repository mit zwei Paketen. `pmcore` enthält die Modelle, die später auch die Steuer-App nutzt. `pmworker` enthält die Ausführung. Echte Pipeline-Schritte (Plan 4), API (Plan 2) und App (Plan 3) docken über die hier festgelegten Schnittstellen an (`Step`, `RollbackActions`, `AlertSink`, `Store`). Nebenläufigkeit läuft über Threads (`concurrent.futures`), weil alle späteren Schritte blockierende Netzwerk-Ein-/Ausgabe sind. Zeit kommt immer über eine injizierte `Clock`.

**Tech Stack:** Python ≥ 3.12 (Entwicklung auf Windows mit 3.12, Worker später Debian 13), Standardbibliothek (`sqlite3`, `zoneinfo`, `concurrent.futures`, `logging`, `dataclasses`, `enum`), `tzdata`, `pytest`.

**Spec:** `docs/superpowers/specs/2026-12-05-proxmox-migrator-teilprojekt-1-design.md` (Abschnitte 3.2, 7.2, 7.3, 7.4, 7.7, 7.8)

## Global Constraints

- Bezeichner, Dateinamen und Code-Kommentare auf Englisch, wie im VM Creator. Meldungen für Admins (Fehlertexte, Alarmtexte, Ereignisse) auf Deutsch.
- `requires-python = ">=3.12"`. Keine Sprachmittel, die erst ab 3.13 existieren. Der Worker läuft später auf Debian 13; dessen Python-Version wird in Plan 5 geprüft.
- Laufzeit-Abhängigkeiten: nur Standardbibliothek plus `tzdata`. Dev: `pytest`. Keine weiteren Pakete ohne Rückfrage.
- **Zugangsdaten nie in Dateien, Datenbank, Logs, Ereignissen oder Alarmen** (Spec 3.2). Alles, was in `Store` oder ein Log geschrieben wird, geht vorher durch `CredentialVault.redact`.
- Der Worker-Kern enthält **keine Löschfunktion** für VMs. Die alte VM wird nie gelöscht (Spec 4, 7.4 Schritt 8).
- Wege B und C sind in Teilprojekt 1 nicht verfügbar: `validate_plan` lehnt sie ab (Spec 2, 7.3).
- Standard-Zeitzone für Wartungsfenster: `Europe/Berlin`.
- **Commits nur nach ausdrücklicher Freigabe durch den User, nie `git push`** (globale Hausregel). Jeder Commit-Schritt unten ist mit „nur nach Freigabe“ markiert.
- Der Testbefehl wird in Task 1 ermittelt und nach Bestätigung durch den User in die Projekt-`CLAUDE.md` eingetragen. Danach ist er maßgeblich.

## Review Focus

1. **Zeitumstellung:** Ein Fenster, das um 02:30 am 28.03.2027 beginnt, gibt es in Europe/Berlin nicht. Es muss beim Anlegen mit verständlicher Meldung abgelehnt werden. Um 02:30 am 31.10.2027 gibt es die Zeit doppelt: Gemeint ist das erste Vorkommen (Sommerzeit). → Test in Task 2.
2. **Geheimnisse auf der Platte:** Nach einem kompletten Fake-Plan, in dem Schritte das Geheimnis absichtlich in Log und Fehlermeldung schreiben, darf es weder in der SQLite-Datei noch in der Log-Datei stehen. → Test in Task 8.
3. **Neustart ohne Zugangsdaten:** Ein Worker-Neustart mitten im Plan führt nie zu einem automatischen Rücksetzen, auch wenn die alte VM schon aus ist (Spec 7.7). → Test in Task 8.
4. **Reihenfolge beim Rücksetzen:** Erst die neue VM stoppen und vom Netz trennen, dann die alte VM starten. Nie zwei VMs mit derselben IP (Spec 7.4 Schritt 8). → Test in Task 7.
5. **Fensterende mitten im Plan:** Nach dem Ende des Wartungsfensters startet keine neue VM mehr. Laufende VMs laufen zu Ende, der Plan pausiert mit Meldung. → Test in Task 8.

## Entscheidungen dieses Plans (nicht in der Spec, Vorschlag des Planers)

- **Wartungsfenster hat ein Ende.** Die Spec nennt nur einen Start. Nach `window.end` startet keine neue VM und keine neue Welle mehr, laufende VMs laufen zu Ende. Begründung: Anti-Ziel „Ausfall über das Wartungsfenster hinaus“.
- **Start-Toleranz 15 Minuten.** Ein zeitgesteuerter Plan startet nur, wenn `start ≤ jetzt ≤ start + 15 min` gilt. Danach ist er „Start verpasst“ (Spec 7.7). Der Wert ist im `Scheduler` einstellbar.
- **„Umgezogen mit Nacharbeit“ zählt für den Wellen-Fortschritt als Erfolg.** Die VM läuft ja auf Proxmox. Sie wird aber im Bericht und im Alarm hervorgehoben.
- **Unklarer Zustand nach Absturz (`probe` → UNKNOWN):** Die VM geht auf „braucht Admin“, ohne automatisches Rücksetzen.

---

## Dateistruktur

```
pyproject.toml
CLAUDE.md
src/pmcore/__init__.py
src/pmcore/models.py        # Kundenprofil, Plan, Welle, VM-Eintrag, Wartungsfenster, Validierung, (De-)Serialisierung
src/pmcore/states.py        # PlanState, VmState, StepName, StepStatus
src/pmworker/__init__.py
src/pmworker/clock.py       # Clock-Protokoll, SystemClock
src/pmworker/vault.py       # Secret, CredentialVault, RedactingFilter
src/pmworker/store.py       # SQLite-Zustandsablage
src/pmworker/alerts.py      # AlertEvent, Alert, AlertSink, AlertDispatcher
src/pmworker/steps/__init__.py
src/pmworker/steps/base.py  # ProbeResult, StepOutcome, StepContext, Step, RollbackActions, PATH_A_ORDER
src/pmworker/pipeline.py    # run_vm
src/pmworker/engine.py      # PlanEngine, recover_after_restart
src/pmworker/scheduler.py   # Scheduler
tests/conftest.py
tests/fakes.py              # FakeClock, FakeStep, FakeRollback, RecordingSink, Fabriken für Testpläne
tests/core/test_models.py
tests/worker/test_vault.py
tests/worker/test_store.py
tests/worker/test_alerts.py
tests/worker/test_steps_base.py
tests/worker/test_pipeline.py
tests/worker/test_engine.py
tests/worker/test_scheduler.py
```

---

### Task 1: Projektgerüst, Testbefehl, Projekt-CLAUDE.md

**Files:**
- Create: `pyproject.toml`, `src/pmcore/__init__.py`, `src/pmworker/__init__.py`, `tests/conftest.py`, `tests/test_smoke.py`, `CLAUDE.md`

**Interfaces:**
- Produces: importierbare Pakete `pmcore`, `pmworker`, jeweils mit `__version__ = "0.1.0"`.

- [ ] **Step 1: Ablageort klären.** Den User fragen, in welchem Ordner das Repository liegen soll (der aktuelle Sitzungsordner ist nur vorübergehend). Dort `git init` erst nach seiner Zustimmung.
- [ ] **Step 2: Failing test schreiben** – `tests/test_smoke.py`:

```python
import pmcore, pmworker

def test_packages_import_and_have_version():
    assert pmcore.__version__ == "0.1.0"
    assert pmworker.__version__ == "0.1.0"
```

- [ ] **Step 3: Test laufen lassen, erwartet: FAIL** (`ModuleNotFoundError`).
- [ ] **Step 4: `pyproject.toml` anlegen.** `requires-python = ">=3.12"`, `dependencies = ["tzdata"]`, `[tool.pytest.ini_options] pythonpath = ["src"]`, `testpaths = ["tests"]`. Die pytest-Version aus `C:\code\Proxmox_vm\requirements-dev.txt` übernehmen und in `requirements-dev.txt` festhalten. venv mit Python 3.12 anlegen.
- [ ] **Step 5: Testbefehl ermitteln und prüfen.** `.venv\Scripts\python.exe -m pytest -q` ausführen, erwartet: `1 passed`. Mit `--collect-only -q` prüfen, dass wirklich alle Testdateien erfasst werden.
- [ ] **Step 6: Projekt-`CLAUDE.md` vorschlagen** (nach Bestätigung durch den User anlegen). Abschnitte:
  - **Testbefehl (maßgeblich):** den geprüften Befehl aus Step 5.
  - **Hinweise:** Spec- und Plan-Pfade; Commits nur auf Wunsch, kein Push.
  - **Fallen:** Erste Zeile: „`zoneinfo` findet unter Windows keine Zeitzonen ohne das Paket `tzdata` → `tzdata` ist Laufzeit-Abhängigkeit, nicht entfernen.“
- [ ] **Step 7: Commit – nur nach Freigabe.** `git commit -m "chore: Projektgerüst für Proxmox Migrator"`

### Task 2: Datenmodelle, Wartungsfenster, Validierung

**Files:**
- Create: `src/pmcore/states.py`, `src/pmcore/models.py`, `tests/core/test_models.py`

**Interfaces:**
- Produces (`pmcore.states`, alle `enum.StrEnum`):
  - `PlanState`: `DRAFT, SCHEDULED, WAITING_FOR_CREDENTIALS, RUNNING, HALTED, PAUSED_WINDOW_END, START_MISSED, DONE, CANCELLED`
  - `VmState`: `PENDING, RUNNING, DONE, DONE_WITH_REWORK, FAILED, NEEDS_ADMIN`
  - `StepName`: `PRECHECK, GUEST_PREP, SHUTDOWN_SOURCE, TRANSFER, CREATE_VM, DRIVER_FALLBACK, FIRST_BOOT, VERIFY`
  - `StepStatus`: `PENDING, RUNNING, DONE, FAILED, TIMED_OUT`
- Produces (`pmcore.models`, alle `@dataclass(frozen=True)`):
  - `MigrationPath(StrEnum)`: `COLD = "A"`, `LIVE = "B"`, `DELTA = "C"`
  - `FailurePolicy(StrEnum)`: `RESTART_SOURCE_AND_HALT = "restart_source_and_halt"`, `HALT_AND_WAIT = "halt_and_wait"`
  - `SourceKind(StrEnum)`: `ESXI = "esxi"`, `HYPERV = "hyperv"`
  - `SourceHost(kind: SourceKind, host: str)`
  - `NetworkMapping(source_network: str, source_vlan: int | None, bridge: str, vlan_tag: int | None)`
  - `CustomerProfile(customer_id: str, name: str, pve_host: str, pve_fingerprint: str, worker_host: str, worker_fingerprint: str, source_hosts: tuple[SourceHost, ...], network_map: tuple[NetworkMapping, ...], failure_policy: FailurePolicy)`
  - `ServiceCheck(port: int)` (nur TCP in Teilprojekt 1)
  - `VmEntry(vm_key: str, source: SourceHost, source_vm_name: str, path: MigrationPath, target_node: str, target_storage: str, vmid: int, service_checks: tuple[ServiceCheck, ...] = (), guest_credential_key: str | None = None)`
  - `Wave(vms: tuple[VmEntry, ...])`
  - `MaintenanceWindow(start_local: datetime, end_local: datetime, tz: str = "Europe/Berlin")` mit `start_utc() -> datetime` und `end_utc() -> datetime` (beide UTC-aware). Hebt `NonexistentLocalTime(ValueError)` bei nicht existierender Ortszeit. Bei doppelter Ortszeit gilt `fold=0` (erstes Vorkommen).
  - `MigrationPlan(plan_id: str, customer_id: str, waves: tuple[Wave, ...], window: MaintenanceWindow | None, max_parallel: int, package_set: str, required_credentials: tuple[str, ...])`. `window=None` heißt „sofort starten“.
  - `validate_plan(plan: MigrationPlan) -> list[str]`: deutsche Fehlermeldungen, leere Liste = gültig.
  - `plan_to_dict(plan) -> dict`, `plan_from_dict(data: dict) -> MigrationPlan`, `profile_to_dict(profile) -> dict`, `profile_from_dict(data: dict) -> CustomerProfile`. Datumswerte als ISO-8601-Strings, JSON-tauglich.

- [ ] **Step 1: Test-Fabriken in `tests/fakes.py` anlegen** (werden von allen späteren Tasks genutzt):
  - `make_profile(failure_policy: FailurePolicy = FailurePolicy.HALT_AND_WAIT) -> CustomerProfile` mit `customer_id="kunde-1"`.
  - `make_plan(waves: int | tuple[Wave, ...] = 1, vms_per_wave: int = 1, path: MigrationPath = MigrationPath.COLD, max_parallel: int = 2, window: MaintenanceWindow | None = None, window_start: str | None = None, window_end: str | None = None, window_minutes: int | None = None, duplicate_vm: bool = False) -> MigrationPlan`.
    - `plan_id="plan-1"`, `customer_id="kunde-1"`, `package_set="2026.12-1"`, `required_credentials=("pve_token",)`.
    - Erzeugte VMs heißen `w{welle}-vm{nr}` (z. B. `w1-vm1`) mit VM-IDs ab 9001 in Erzeugungsreihenfolge.
    - `window_start`/`window_end` sind Ortszeiten im ISO-Format. `window_minutes` setzt das Ende relativ zum Start (Start ohne Angabe: `2027-01-09T22:00`). Ohne Ende gilt Start + 8 h.
    - `duplicate_vm=True` hängt eine zweite VM mit Schlüssel `w1-vm1` und VM-ID 9001 an.
- [ ] **Step 2: Failing tests schreiben** – `tests/core/test_models.py`.

```python
def test_plan_roundtrip_through_dict_is_lossless():
    plan = make_plan()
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
```

- [ ] **Step 3: Tests laufen lassen, erwartet: FAIL** (ImportError).
- [ ] **Step 4: `states.py` und `models.py` implementieren.** Eine Ortszeit gilt als nicht existierend, wenn die Umrechnung Ortszeit → UTC → Ortszeit nicht dieselbe Wanduhrzeit ergibt. `validate_plan` fängt `NonexistentLocalTime` ab und meldet „Startzeit … existiert wegen der Zeitumstellung nicht“.
- [ ] **Step 5: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 6: Commit – nur nach Freigabe.** `git commit -m "feat(core): Modelle, Wartungsfenster und Plan-Validierung"`

### Task 3: Zugangsdaten-Tresor und Schwärzen

**Files:**
- Create: `src/pmworker/vault.py`, `tests/worker/test_vault.py`

**Interfaces:**
- Produces:
  - `Secret(value: str)`: `reveal() -> str`. `repr()` und `str()` liefern `"Secret(***)"`.
  - `CredentialVault`:
    - `put(plan_id: str, key: str, value: str, entered_by: str) -> None`
    - `get(plan_id: str, key: str) -> Secret`. Fehlt der Eintrag, kommt `KeyError` mit nur dem Schlüsselnamen in der Meldung.
    - `missing(plan_id: str, required: Iterable[str]) -> list[str]`
    - `entered_by(plan_id: str, key: str) -> str`
    - `clear(plan_id: str) -> None`
    - `redact(text: str) -> str`: ersetzt jeden gespeicherten Wert aller Pläne durch `***`, längste Werte zuerst.
  - `RedactingFilter(vault: CredentialVault)` als `logging.Filter`: schwärzt `record.getMessage()` und setzt `record.args = ()`.
- Nur im Arbeitsspeicher. Keine Methode schreibt auf die Platte (Spec 3.2).

- [ ] **Step 1: Failing tests schreiben.**

```python
def test_secret_never_shows_value_in_repr_or_str():
    s = Secret("S3cr3t-4711")
    assert "S3cr3t" not in repr(s) and "S3cr3t" not in str(s) and s.reveal() == "S3cr3t-4711"

def test_missing_lists_required_keys_not_yet_entered():
    v = CredentialVault(); v.put("p1", "pve_token", "x" * 20, entered_by="admin-a")
    assert v.missing("p1", ["pve_token", "esxi_login"]) == ["esxi_login"]

def test_get_unknown_key_error_names_key_only():
    v = CredentialVault(); v.put("p1", "pve_token", "geheim-123", entered_by="a")
    with pytest.raises(KeyError) as exc:
        v.get("p1", "esxi_login")
    assert "geheim" not in str(exc.value)

def test_redact_replaces_all_stored_values_longest_first():
    v = CredentialVault(); v.put("p1", "a", "abc123", entered_by="x"); v.put("p2", "b", "abc123XYZ", entered_by="x")
    assert v.redact("token=abc123XYZ pw=abc123") == "token=*** pw=***"

def test_clear_forgets_plan_secrets():
    v = CredentialVault(); v.put("p1", "a", "wert-1", entered_by="x"); v.clear("p1")
    assert v.missing("p1", ["a"]) == ["a"] and v.redact("wert-1") == "wert-1"

def test_redacting_filter_scrubs_formatted_log_message(caplog):
    v = CredentialVault(); v.put("p1", "a", "S3cr3t-4711", entered_by="x")
    log = logging.getLogger("t"); log.addFilter(RedactingFilter(v))
    log.warning("login mit %s fehlgeschlagen", "S3cr3t-4711")
    assert "S3cr3t" not in caplog.text and "***" in caplog.text
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `vault.py` implementieren.** Ein `threading.Lock` schützt die internen Dicts, weil später mehrere VM-Threads lesen.
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 5: Commit – nur nach Freigabe.** `git commit -m "feat(worker): Zugangsdaten-Tresor im RAM mit Schwärzen"`

### Task 4: Zustandsablage (SQLite)

**Files:**
- Create: `src/pmworker/store.py`, `tests/worker/test_store.py`

**Interfaces:**
- Consumes: `MigrationPlan`, `plan_to_dict`/`plan_from_dict` (Task 2), `PlanState`, `VmState`, `StepName`, `StepStatus` (Task 2).
- Produces: `Store(path: Path, redact: Callable[[str], str] = lambda s: s)` mit:
  - **Pläne:**
    - `save_plan(plan: MigrationPlan, state: PlanState) -> None` (legt an oder ersetzt)
    - `load_plan(plan_id: str) -> MigrationPlan`, `plan_state(plan_id: str) -> PlanState`
    - `set_plan_state(plan_id: str, state: PlanState) -> None`
    - `list_plans() -> list[tuple[str, PlanState]]`
    - `mark_started(plan_id: str, at: datetime) -> None`, `started_at(plan_id: str) -> datetime | None`
  - **VMs und Schritte:**
    - `set_vm_state(plan_id: str, vm_key: str, state: VmState) -> None`, `vm_state(plan_id: str, vm_key: str) -> VmState` (Standard `PENDING`)
    - `set_step(plan_id: str, vm_key: str, step: StepName, status: StepStatus, detail: str = "") -> None`, `step_status(plan_id: str, vm_key: str, step: StepName) -> StepStatus` (Standard `PENDING`)
  - **Ereignisse:**
    - `append_event(plan_id: str, kind: str, message: str, actor: str | None = None, at: datetime | None = None) -> None`
    - `events(plan_id: str) -> list[Event]` mit `Event(at: datetime, kind: str, message: str, actor: str | None)`
  - `close() -> None`
- Jeder freie Text (`detail`, `message`) geht vor dem Schreiben durch `redact`.
- WAL-Modus, Tabelle `schema_version` mit Wert `1`.
- Ein `threading.Lock` um alle Schreibzugriffe. Die Verbindung wird mit `check_same_thread=False` geöffnet.

- [ ] **Step 1: Failing tests schreiben.**

```python
def test_plan_and_state_survive_reopen(tmp_path):
    db = tmp_path / "w.sqlite"; s = Store(db); s.save_plan(make_plan(), PlanState.SCHEDULED); s.close()
    s2 = Store(db)
    assert s2.load_plan("plan-1") == make_plan() and s2.plan_state("plan-1") == PlanState.SCHEDULED

def test_step_and_vm_state_default_to_pending_and_persist(tmp_path):
    s = Store(tmp_path / "w.sqlite"); s.save_plan(make_plan(), PlanState.RUNNING)
    assert s.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.PENDING
    s.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    assert s.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.RUNNING

def test_free_text_is_redacted_before_write(tmp_path):
    db = tmp_path / "w.sqlite"
    s = Store(db, redact=lambda t: t.replace("S3cr3t", "***")); s.save_plan(make_plan(), PlanState.RUNNING)
    s.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.FAILED, detail="pw S3cr3t")
    s.append_event("plan-1", "info", "token S3cr3t", actor="admin-a"); s.close()
    assert b"S3cr3t" not in db.read_bytes()

def test_events_keep_order_and_actor(tmp_path):
    s = Store(tmp_path / "w.sqlite"); s.save_plan(make_plan(), PlanState.RUNNING)
    s.append_event("plan-1", "started", "Plan gestartet", actor="admin-a"); s.append_event("plan-1", "done", "fertig")
    assert [(e.kind, e.actor) for e in s.events("plan-1")] == [("started", "admin-a"), ("done", None)]

def test_started_at_roundtrip(tmp_path):
    s = Store(tmp_path / "w.sqlite"); s.save_plan(make_plan(), PlanState.RUNNING)
    at = datetime(2027, 1, 9, 21, 0, tzinfo=UTC); s.mark_started("plan-1", at)
    assert s.started_at("plan-1") == at
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `store.py` implementieren.** Pläne als JSON aus `plan_to_dict` speichern, Zeitstempel als ISO-8601 in UTC.
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.** Nach `close()` auch die Dateien `-wal`/`-shm` prüfen: Im Test `free_text_is_redacted` vor dem Lesen `close()` aufrufen, damit der WAL eingespielt ist.
- [ ] **Step 5: Commit – nur nach Freigabe.** `git commit -m "feat(worker): SQLite-Zustandsablage mit Schwärzen"`

### Task 5: Alarm-Schnittstelle

**Files:**
- Create: `src/pmworker/alerts.py`, `tests/worker/test_alerts.py`; ergänzen: `tests/fakes.py` (`RecordingSink`)

**Interfaces:**
- Consumes: `StepName` (Task 2).
- Produces:
  - `AlertEvent(StrEnum)`: `PLAN_STARTED, PLAN_FINISHED, VM_FAILED, SOURCE_RESTARTED, PLAN_HALTED, WAITING_FOR_CREDENTIALS, START_MISSED, STEP_TIMEOUT` (Spec 7.8).
  - `Alert(event: AlertEvent, customer_id: str, plan_id: str, vm_key: str | None = None, step: StepName | None = None, message: str = "")` als frozen dataclass.
  - `AlertSink(Protocol)`: `send(alert: Alert) -> None`.
  - `AlertDispatcher(sinks: Sequence[AlertSink], redact: Callable[[str], str], log: logging.Logger)` mit `emit(alert: Alert) -> None`.
- `emit` schwärzt `message`, ruft jeden Sink auf und wirft **nie**: Ein Fehler eines Sinks wird geloggt (ohne Geheimnis), die anderen Sinks werden trotzdem bedient.
- Der echte Teams-Sender kommt in Plan 2 (nach Schreibtisch-Prüfung D2).

- [ ] **Step 1: Failing tests schreiben.**

```python
def test_emit_redacts_message_before_sinks():
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=lambda t: t.replace("S3cr3t", "***"), log=logging.getLogger("t"))
    d.emit(Alert(AlertEvent.VM_FAILED, "kunde-1", "plan-1", "w1-vm1", StepName.TRANSFER, "pw S3cr3t falsch"))
    assert sink.alerts[0].message == "pw *** falsch"

def test_failing_sink_does_not_raise_and_others_still_receive(caplog):
    class Boom:
        def send(self, alert): raise ConnectionError("teams down")
    ok = RecordingSink(); d = AlertDispatcher([Boom(), ok], redact=lambda t: t, log=logging.getLogger("t"))
    d.emit(Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1"))
    assert len(ok.alerts) == 1 and "teams down" in caplog.text
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `alerts.py` implementieren.**
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 5: Commit – nur nach Freigabe.** `git commit -m "feat(worker): Alarm-Schnittstelle mit fehlertolerantem Versand"`

### Task 6: Schritt-Vertrag und Test-Fakes

**Files:**
- Create: `src/pmworker/clock.py`, `src/pmworker/steps/__init__.py`, `src/pmworker/steps/base.py`, `tests/worker/test_steps_base.py`; ergänzen: `tests/fakes.py`

**Interfaces:**
- Consumes: `MigrationPlan`, `VmEntry` (Task 2), `StepName` (Task 2), `Secret` (Task 3).
- Produces (`pmworker.clock`):
  - `Clock(Protocol)`: `now() -> datetime` (UTC-aware)
  - `SystemClock`
- Produces (`pmworker.steps.base`):
  - `ProbeResult(StrEnum)`: `DONE, NOT_DONE, UNKNOWN`
  - `StepOutcome(ok: bool, message: str = "", needs_rework: bool = False, data: dict = {})` (Default über `field(default_factory=dict)`)
  - `StepContext(plan: MigrationPlan, vm: VmEntry, credential: Callable[[str], Secret], log: logging.Logger, cancel: threading.Event, shared: dict)`. `shared` ist der Platz für Daten zwischen Schritten derselben VM, z. B. die ausgelesene IP-Konfiguration.
  - `Step(Protocol)`:
    - Attribute `name: StepName` und `timeout_s: float`
    - `probe(ctx: StepContext) -> ProbeResult`: Ist die Wirkung des Schritts schon eingetreten? Wird nach einem Absturz für einen Schritt im Zustand RUNNING aufgerufen.
    - `run(ctx: StepContext) -> StepOutcome`: Muss `ctx.cancel` regelmäßig prüfen und bei gesetztem Signal zügig zurückkehren.
  - `RollbackActions(Protocol)`: `stop_and_detach_new(ctx: StepContext) -> None`, `start_source(ctx: StepContext) -> None`
  - `PATH_A_ORDER: tuple[StepName, ...] = (PRECHECK, GUEST_PREP, SHUTDOWN_SOURCE, TRANSFER, CREATE_VM, DRIVER_FALLBACK, FIRST_BOOT, VERIFY)` (Spec 7.4)
- Produces (`tests/fakes.py`):
  - `FakeClock(start: datetime)` mit `now()`, `advance(td: timedelta)`, `set_utc(iso: str)` und `set_local(iso: str, tz: str = "Europe/Berlin")`
  - `FakeStep(name: StepName, behavior: Literal["ok", "fail", "raise", "hang", "rework"] = "ok", probe_result: ProbeResult = ProbeResult.NOT_DONE, timeout_s: float = 1.0, log_text: str = "")` mit Zählern `runs`, `probes`. `"hang"` wartet auf `ctx.cancel`. `log_text` wird über `ctx.log` geschrieben und steht in der `message` bei `"fail"`/`"raise"`.
  - `FakeRollback(fail: bool = False)` mit `calls: list[str]`
  - `RecordingSink` (aus Task 5) mit `alerts: list[Alert]` und `events() -> list[AlertEvent]`
  - `fake_steps(**behaviors) -> list[FakeStep]` in `PATH_A_ORDER`, z. B. `fake_steps(TRANSFER="fail")`

- [ ] **Step 1: Failing tests schreiben.**

```python
def test_path_a_order_matches_spec():
    assert [s.value for s in PATH_A_ORDER] == ["PRECHECK", "GUEST_PREP", "SHUTDOWN_SOURCE", "TRANSFER",
                                               "CREATE_VM", "DRIVER_FALLBACK", "FIRST_BOOT", "VERIFY"]

def test_fake_steps_satisfy_step_protocol_and_follow_path_a():
    steps = fake_steps(TRANSFER="fail")
    assert [s.name for s in steps] == list(PATH_A_ORDER)
    assert all(isinstance(s, Step) for s in steps)  # Step ist @runtime_checkable
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `clock.py`, `steps/base.py` und die Fakes implementieren.** `Step` und `RollbackActions` werden mit `@runtime_checkable` markiert.
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 5: Commit – nur nach Freigabe.** `git commit -m "feat(worker): Schritt-Vertrag mit probe/run und Test-Fakes"`

### Task 7: Pipeline pro VM

**Files:**
- Create: `src/pmworker/pipeline.py`, `tests/worker/test_pipeline.py`

**Interfaces:**
- Consumes: `Store` (Task 4), `AlertDispatcher`/`Alert`/`AlertEvent` (Task 5), `Step`, `StepContext`, `RollbackActions`, `ProbeResult` (Task 6), `FailurePolicy` (Task 2).
- Produces: `VmResult(state: VmState, failed_step: StepName | None, message: str)` und
  `run_vm(ctx: StepContext, steps: Sequence[Step], store: Store, rollback: RollbackActions, policy: FailurePolicy, alerts: AlertDispatcher, customer_id: str) -> VmResult`

Regeln (Spec 7.4, 7.7):

| Lage | Verhalten |
|---|---|
| Schritt im Store `DONE` | überspringen |
| Schritt im Store `RUNNING` (Fortsetzen nach Absturz) | `probe`: DONE → als DONE markieren, weiter; NOT_DONE → erneut `run`; UNKNOWN → VM `NEEDS_ADMIN`, **kein** Rücksetzen, Alarm `VM_FAILED` |
| `run` dauert länger als `timeout_s` | `ctx.cancel` setzen, Schritt `TIMED_OUT`, Alarm `STEP_TIMEOUT`, dann wie Fehlschlag |
| `run` liefert `ok=False` oder wirft | Schritt `FAILED` (Meldung geschwärzt), Alarm `VM_FAILED` |
| Fehlschlag **nach** erledigtem `SHUTDOWN_SOURCE` und Policy `RESTART_SOURCE_AND_HALT` | `rollback.stop_and_detach_new(ctx)`, **danach** `rollback.start_source(ctx)`, Ereignis + Alarm `SOURCE_RESTARTED`, VM `FAILED` |
| Rücksetzen wirft | VM `NEEDS_ADMIN`, Alarm `VM_FAILED` mit Hinweis „Rücksetzen fehlgeschlagen“ |
| Fehlschlag **nach** `SHUTDOWN_SOURCE` mit Policy `HALT_AND_WAIT` | kein Rücksetzen, VM `FAILED` |
| Fehlschlag **vor** erledigtem `SHUTDOWN_SOURCE` | kein Rücksetzen (alte VM läuft noch), VM `FAILED` |
| Ein Schritt meldet `needs_rework=True` | am Ende `DONE_WITH_REWORK` statt `DONE` |

- [ ] **Step 1: Failing tests schreiben.** Die Fixture `pipeline_env` in `tests/conftest.py` stellt bereit:
  - tmp-`store` mit gespeichertem `make_plan()`, `vault`, `sink` (RecordingSink), `alerts` (Dispatcher mit `vault.redact`)
  - `ctx` für VM `w1-vm1`
  - `run(steps, rollback=None, policy=FailurePolicy.HALT_AND_WAIT) -> VmResult`, das `run_vm(ctx, steps, store, rollback or FakeRollback(), policy, alerts, "kunde-1")` aufruft

```python
def test_all_ok_marks_every_step_done_and_vm_done(pipeline_env):
    r = pipeline_env.run(fake_steps())
    assert r.state == VmState.DONE
    assert all(pipeline_env.store.step_status("plan-1", "w1-vm1", s) == StepStatus.DONE for s in PATH_A_ORDER)

def test_rework_flag_yields_done_with_rework(pipeline_env):
    assert pipeline_env.run(fake_steps(FIRST_BOOT="rework")).state == VmState.DONE_WITH_REWORK

def test_failure_after_shutdown_rolls_back_new_vm_before_starting_source(pipeline_env):
    rb = FakeRollback()
    r = pipeline_env.run(fake_steps(VERIFY="fail"), rb, FailurePolicy.RESTART_SOURCE_AND_HALT)
    assert rb.calls == ["stop_and_detach_new", "start_source"]
    assert r.state == VmState.FAILED and r.failed_step == StepName.VERIFY
    assert pipeline_env.sink.events() == [AlertEvent.VM_FAILED, AlertEvent.SOURCE_RESTARTED]

def test_failure_after_shutdown_with_halt_and_wait_does_not_touch_source(pipeline_env):
    rb = FakeRollback(); pipeline_env.run(fake_steps(TRANSFER="fail"), rb, FailurePolicy.HALT_AND_WAIT)
    assert rb.calls == []

def test_failure_before_shutdown_never_rolls_back(pipeline_env):
    rb = FakeRollback(); pipeline_env.run(fake_steps(GUEST_PREP="fail"), rb, FailurePolicy.RESTART_SOURCE_AND_HALT)
    assert rb.calls == []

def test_rollback_error_needs_admin(pipeline_env):
    r = pipeline_env.run(fake_steps(VERIFY="fail"), FakeRollback(fail=True), FailurePolicy.RESTART_SOURCE_AND_HALT)
    assert r.state == VmState.NEEDS_ADMIN

def test_hanging_step_times_out_and_cancels(pipeline_env):
    steps = fake_steps(TRANSFER="hang"); steps[3].timeout_s = 0.2
    pipeline_env.run(steps)
    assert pipeline_env.store.step_status("plan-1", "w1-vm1", StepName.TRANSFER) == StepStatus.TIMED_OUT
    assert pipeline_env.ctx.cancel.is_set() and AlertEvent.STEP_TIMEOUT in [a.event for a in pipeline_env.sink.alerts]

@pytest.mark.parametrize("probe, expected_runs, expected_state", [
    (ProbeResult.DONE, 0, VmState.DONE), (ProbeResult.NOT_DONE, 1, VmState.DONE), (ProbeResult.UNKNOWN, 0, VmState.NEEDS_ADMIN)])
def test_resume_probes_step_left_running(pipeline_env, probe, expected_runs, expected_state):
    for s in PATH_A_ORDER[:3]:
        pipeline_env.store.set_step("plan-1", "w1-vm1", s, StepStatus.DONE)
    pipeline_env.store.set_step("plan-1", "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    steps = fake_steps(); steps[3].probe_result = probe
    rb = FakeRollback()
    r = run_vm(pipeline_env.ctx, steps, pipeline_env.store, rb, FailurePolicy.RESTART_SOURCE_AND_HALT, pipeline_env.alerts, "kunde-1")
    assert steps[3].runs == expected_runs and r.state == expected_state and rb.calls == []
    assert steps[0].runs == 0  # erledigte Schritte werden nicht wiederholt
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `run_vm` implementieren.** Jeder Schritt läuft in einem eigenen Thread (`ThreadPoolExecutor(max_workers=1)`, `future.result(timeout=step.timeout_s)`). Bei einer Zeitüberschreitung wird der Thread nicht abgewartet. Status-Übergänge: `RUNNING` vor `run`, danach `DONE`/`FAILED`/`TIMED_OUT`.
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 5: Commit – nur nach Freigabe.** `git commit -m "feat(worker): Pipeline pro VM mit Fortsetzen, Zeitlimit und Rücksetzen"`

### Task 8: Wellen-Engine und Wiederanlauf nach Neustart

**Files:**
- Create: `src/pmworker/engine.py`, `tests/worker/test_engine.py`

**Interfaces:**
- Consumes: `run_vm`, `VmResult` (Task 7), `Store` (Task 4), `CredentialVault` (Task 3), `AlertDispatcher` (Task 5), `Clock` (Task 6), `CustomerProfile` (Task 2).
- Produces:
  - `PlanEngine(store: Store, vault: CredentialVault, alerts: AlertDispatcher, step_factory: Callable[[VmEntry], Sequence[Step]], rollback: RollbackActions, profile_lookup: Callable[[str], CustomerProfile], clock: Clock, log: logging.Logger)` mit `run(plan_id: str) -> PlanState`
  - `recover_after_restart(store: Store, alerts: AlertDispatcher) -> list[str]` (IDs der betroffenen Pläne; `customer_id` für Alarme kommt aus dem gespeicherten Plan)

Regeln (Spec 7.3, 7.7; Planer-Entscheidungen oben):
- **Vor dem Start:** Fehlen Zugangsdaten (`vault.missing(plan_id, plan.required_credentials)`), geht der Plan auf `WAITING_FOR_CREDENTIALS` mit Alarm. Sonst `RUNNING`, `mark_started` beim ersten Start, Alarm `PLAN_STARTED`.
- **Ablauf:** Wellen laufen in Reihenfolge. VMs mit Zustand `DONE`/`DONE_WITH_REWORK` werden übersprungen (Fortsetzen). Innerhalb einer Welle laufen höchstens `plan.max_parallel` VMs gleichzeitig.
- **Fensterende:** Vor dem Start **jeder** VM wird geprüft, ob `clock.now() < plan.window.end_utc()` gilt (bei `window=None` immer wahr). Sonst startet die VM nicht. Laufende VMs laufen zu Ende, danach `PAUSED_WINDOW_END` mit Alarm `PLAN_HALTED` („Wartungsfenster beendet“).
- **Fehler:** Hat eine VM der Welle den Zustand `FAILED` oder `NEEDS_ADMIN`, laufen die übrigen bereits gestarteten VMs der Welle zu Ende. Danach `HALTED`, Alarm `PLAN_HALTED`, keine weitere Welle.
- **Abschluss:** Alle Wellen erledigt → `DONE`, Alarm `PLAN_FINISHED` mit Anzahl „umgezogen / mit Nacharbeit“.
- **`recover_after_restart`:** Jeder Plan im Zustand `RUNNING` geht auf `WAITING_FOR_CREDENTIALS`, mit Ereignis und Alarm. Schritte bleiben, wie sie sind; `RUNNING`-Schritte werden beim Fortsetzen über `probe` geklärt. **Ruft nie `RollbackActions` auf.**

- [ ] **Step 1: Failing tests schreiben.** Die Fixture `engine_env` in `tests/conftest.py` stellt bereit:
  - **Grundausstattung:** `store` (tmp, Pfad in `db_path`), `vault` (mit allen `required_credentials` des Plans befüllt, sobald `save` aufgerufen wird), `sink`, `alerts`, `clock` (FakeClock, Start 2027-01-09 22:00 Ortszeit), `rollback` (FakeRollback), `profile_lookup`, `engine`.
  - **Vorbereitung:**
    - `save(plan, state=PlanState.SCHEDULED)`
    - `engine_with(vault=...)`: gleiche Engine mit anderem Tresor
    - `fail(vm_key, step_name, message="")`: dieser Schritt dieser VM liefert `ok=False`
    - `steps_log_text(text)`: alle Fake-Schritte schreiben `text` ins Log
    - `log_to_file(path)`: hängt einen FileHandler mit `RedactingFilter` an den Engine-Logger
    - `advance_clock_when_vm_finishes(vm_key, minutes)`
  - **Beobachtung:**
    - `vm_start_order() -> list[str]`, `max_concurrent_vms() -> int`, `runs_for(vm_key) -> int` (gezählt über die `step_factory`)

```python
def test_waves_run_in_order_and_plan_finishes(engine_env):
    plan = make_plan(waves=2, vms_per_wave=2); engine_env.save(plan)
    assert engine_env.engine.run(plan.plan_id) == PlanState.DONE
    assert set(engine_env.vm_start_order()[:2]) == {"w1-vm1", "w1-vm2"}  # Welle 1 komplett vor Welle 2
    assert engine_env.sink.events()[0] == AlertEvent.PLAN_STARTED and engine_env.sink.events()[-1] == AlertEvent.PLAN_FINISHED

def test_max_parallel_is_respected(engine_env):
    plan = make_plan(waves=1, vms_per_wave=5, max_parallel=2); engine_env.save(plan)
    engine_env.engine.run(plan.plan_id)
    assert engine_env.max_concurrent_vms() == 2

def test_failure_lets_wave_finish_and_stops_before_next_wave(engine_env):
    plan = make_plan(waves=2, vms_per_wave=2); engine_env.save(plan); engine_env.fail("w1-vm1", "TRANSFER")
    assert engine_env.engine.run(plan.plan_id) == PlanState.HALTED
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm2") == VmState.DONE
    assert engine_env.store.vm_state(plan.plan_id, "w2-vm1") == VmState.PENDING

def test_missing_credentials_waits_and_alerts(engine_env):
    plan = make_plan(); engine_env.save(plan); engine_env.vault.clear(plan.plan_id)
    assert engine_env.engine.run(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.sink.events() == [AlertEvent.WAITING_FOR_CREDENTIALS]

def test_no_new_vm_starts_after_window_end_running_ones_finish(engine_env):
    plan = make_plan(waves=1, vms_per_wave=3, max_parallel=1, window_minutes=60); engine_env.save(plan)
    engine_env.advance_clock_when_vm_finishes("w1-vm1", minutes=61)
    assert engine_env.engine.run(plan.plan_id) == PlanState.PAUSED_WINDOW_END
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm1") == VmState.DONE
    assert engine_env.store.vm_state(plan.plan_id, "w1-vm2") == VmState.PENDING

def test_resume_skips_vms_already_done(engine_env):
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan)
    engine_env.store.set_vm_state(plan.plan_id, "w1-vm1", VmState.DONE)
    engine_env.engine.run(plan.plan_id)
    assert engine_env.runs_for("w1-vm1") == 0

def test_restart_without_credentials_never_rolls_back(engine_env):
    plan = make_plan(); engine_env.save(plan, state=PlanState.RUNNING)
    engine_env.store.set_step(plan.plan_id, "w1-vm1", StepName.SHUTDOWN_SOURCE, StepStatus.DONE)
    engine_env.store.set_step(plan.plan_id, "w1-vm1", StepName.TRANSFER, StepStatus.RUNNING)
    fresh_vault = CredentialVault()  # Neustart: RAM leer
    assert recover_after_restart(engine_env.store, engine_env.alerts) == [plan.plan_id]
    assert engine_env.store.plan_state(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.rollback.calls == []
    assert engine_env.engine_with(vault=fresh_vault).run(plan.plan_id) == PlanState.WAITING_FOR_CREDENTIALS
    assert engine_env.rollback.calls == []

def test_secret_never_reaches_disk_after_full_run(engine_env, tmp_path):
    secret = "S3cr3t-Wert-4711"
    plan = make_plan(waves=1, vms_per_wave=2); engine_env.save(plan)
    engine_env.vault.put(plan.plan_id, "pve_token", secret, entered_by="admin-a")
    engine_env.log_to_file(tmp_path / "worker.log")  # Logger mit RedactingFilter
    engine_env.steps_log_text(f"login mit {secret}"); engine_env.fail("w1-vm2", "VERIFY", message=f"pw {secret} abgelehnt")
    engine_env.engine.run(plan.plan_id); engine_env.store.close()
    for f in [engine_env.db_path, tmp_path / "worker.log", *engine_env.db_path.parent.glob("*.sqlite-*")]:
        assert secret.encode() not in f.read_bytes()
    assert all(secret not in a.message for a in engine_env.sink.alerts)
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `PlanEngine.run` und `recover_after_restart` implementieren.** Die Welle über `ThreadPoolExecutor(max_workers=plan.max_parallel)`. Die Prüfung des Fensterendes passiert im Einreich-Schleifenkopf, nicht im VM-Thread. Pro VM einen eigenen `StepContext` mit eigenem `cancel`-Event und `credential = lambda key: vault.get(plan_id, key)`.
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 5: Gesamten Testbefehl laufen lassen, erwartet: alle grün, nichts übersprungen.**
- [ ] **Step 6: Commit – nur nach Freigabe.** `git commit -m "feat(worker): Wellen-Engine mit Fensterende und Wiederanlauf"`

### Task 9: Zeitplaner

**Files:**
- Create: `src/pmworker/scheduler.py`, `tests/worker/test_scheduler.py`

**Interfaces:**
- Consumes: `Store` (Task 4), `CredentialVault` (Task 3), `AlertDispatcher` (Task 5), `Clock` (Task 6), `PlanState` (Task 2).
- Produces: `Scheduler(store: Store, vault: CredentialVault, alerts: AlertDispatcher, clock: Clock, start_plan: Callable[[str], None], start_grace: timedelta = timedelta(minutes=15))` mit `tick() -> dict[str, PlanState]` (nur geänderte Pläne).
- Die Fixture `sched_env` stellt bereit:
  - `store`, `vault`, `sink`, `clock` (FakeClock)
  - `save(plan, state)`: befüllt auch die Zugangsdaten
  - `tick()`, `started: list[str]` (Rekorder für `start_plan`)
  - `fill_credentials(plan_id)`, `utc(local_iso) -> datetime`
- `start_plan` ist im Betrieb „`PlanEngine.run` in einem Hintergrund-Thread“. In Tests ist es ein Rekorder. Plan 2 verdrahtet das, ebenso einen Taktgeber, der `tick()` z. B. alle 20 s aufruft.

Regeln für `tick()`:

| Plan | Bedingung | Ergebnis |
|---|---|---|
| `SCHEDULED`, `window=None` | Zugangsdaten vollständig | `start_plan`, Zustand bleibt (Engine setzt `RUNNING`) |
| `SCHEDULED`, mit Fenster | `now < start` | nichts |
| `SCHEDULED` / `WAITING_FOR_CREDENTIALS`, noch nie gestartet (`started_at is None`) | `start ≤ now ≤ start + grace` | Zugangsdaten vollständig → `start_plan`; sonst `WAITING_FOR_CREDENTIALS` (Alarm nur beim ersten Übergang) |
| dito | `now > start + grace` | `START_MISSED`, Alarm `START_MISSED`, **kein** Start |
| `WAITING_FOR_CREDENTIALS`, schon gestartet (Wiederanlauf) | Zugangsdaten vollständig, `now < window.end` (oder kein Fenster) | `start_plan` (Fortsetzen) |
| dito | `now ≥ window.end` | `PAUSED_WINDOW_END`, Alarm `PLAN_HALTED` |

- [ ] **Step 1: Failing tests schreiben.**

```python
def test_scheduled_plan_starts_at_window_start(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T21:59"); assert sched_env.tick() == {} and sched_env.started == []
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick(); assert sched_env.started == ["plan-1"]

def test_start_within_grace_still_starts(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:15"); sched_env.tick(); assert sched_env.started == ["plan-1"]

def test_start_after_grace_is_missed_and_never_started_late(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED)
    sched_env.clock.set_local("2027-01-09T22:16")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED}
    assert sched_env.started == [] and sched_env.sink.events() == [AlertEvent.START_MISSED]

def test_missing_credentials_at_start_waits_then_starts_when_entered_in_grace(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-09T22:00"); assert sched_env.tick() == {"plan-1": PlanState.WAITING_FOR_CREDENTIALS}
    sched_env.tick(); assert sched_env.sink.events().count(AlertEvent.WAITING_FOR_CREDENTIALS) == 1
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-09T22:10"); sched_env.tick()
    assert sched_env.started == ["plan-1"]

def test_credentials_entered_after_grace_means_missed(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00"), PlanState.SCHEDULED); sched_env.vault.clear("plan-1")
    sched_env.clock.set_local("2027-01-09T22:00"); sched_env.tick()
    sched_env.fill_credentials("plan-1"); sched_env.clock.set_local("2027-01-09T22:30")
    assert sched_env.tick() == {"plan-1": PlanState.START_MISSED} and sched_env.started == []

def test_resumed_plan_continues_only_inside_window(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    sched_env.clock.set_local("2027-01-10T04:00"); sched_env.tick(); assert sched_env.started == ["plan-1"]

def test_resumed_plan_after_window_end_pauses(sched_env):
    sched_env.save(make_plan(window_start="2027-01-09T22:00", window_end="2027-01-10T05:00"), PlanState.WAITING_FOR_CREDENTIALS)
    sched_env.store.mark_started("plan-1", sched_env.utc("2027-01-09T22:00"))
    sched_env.clock.set_local("2027-01-10T05:00")
    assert sched_env.tick() == {"plan-1": PlanState.PAUSED_WINDOW_END} and sched_env.started == []

def test_start_on_dst_end_night_uses_first_occurrence(sched_env):
    sched_env.save(make_plan(window_start="2027-10-31T02:30", window_end="2027-10-31T05:00"), PlanState.SCHEDULED)
    sched_env.clock.set_utc("2027-10-31T00:30"); sched_env.tick(); assert sched_env.started == ["plan-1"]
```

- [ ] **Step 2: Tests laufen lassen, erwartet: FAIL.**
- [ ] **Step 3: `Scheduler.tick` implementieren.**
- [ ] **Step 4: Tests laufen lassen, erwartet: PASS.**
- [ ] **Step 5: Gesamten Testbefehl laufen lassen, erwartet: alle grün, nichts übersprungen.** Ergebnis (Anzahl Tests) in der Projekt-`CLAUDE.md` unter dem Testbefehl festhalten, wie im VM Creator.
- [ ] **Step 6: Commit – nur nach Freigabe.** `git commit -m "feat(worker): Zeitplaner mit Start-Toleranz und Wiederanlauf"`

---

## Nicht in diesem Plan (siehe Fahrplan)

API, Admin-Identitäten, Zustands-Endpunkt, Teams-Sender (Plan 2) · Steuer-App (Plan 3) · echte Schritte und `RollbackActions` gegen Proxmox/ESXi/Hyper-V (Plan 4) · Worker-Image, Update, Paketstände (Plan 5) · KI-Werkzeugschicht (Teilprojekt 5).
