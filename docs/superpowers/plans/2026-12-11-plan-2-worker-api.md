# Plan 2 – Worker-API und Admin-Identitäten: Umsetzungsplan

> **Für agentische Ausführung:** PFLICHT-SKILL: superpowers:subagent-driven-development (empfohlen) oder superpowers:executing-plans, Aufgabe für Aufgabe. Schritte nutzen Checkboxen (`- [ ]`). Vor Task 1 einen eigenen Branch `plan-2-worker-api` von `main` anlegen. Committen nur, wenn der User das für diese Ausführung freigibt (Hausregel); sonst gilt wie in Plan 1 der Git-Index als Baseline.

**Ziel:** Der Worker aus Plan 1 wird zu einem lauffähigen Dienst. Admins mit eigener Identität steuern ihn über HTTPS mit Fingerabdruck, PRTG fragt seinen Zustand ab, und Alarme gehen per Workflows-Webhook nach Teams.

**Architektur:** Die Schichten liegen dünn übereinander:
- `server.py` ist ein TLS-Adapter um `http.server`.
- `api.py` und `api_routes.py` bilden einen reinen Dispatcher (`Request` → `Response`). Er lässt sich ohne Sockets testen.
- `commands.py` enthält die Admin-Aktionen auf Plänen: Zustandswechsel per Compare-and-Set, Akteur im Ereignisprotokoll.
- Darunter liegen Store, Engine und Scheduler aus Plan 1.
- Identitäten (`admins.py`) liegen in einer eigenen SQLite-Datei. Die Zustandsablage aus Plan 1 bleibt bei Schema-Version 1.

**Tech-Stack:** Python 3.12, Standardbibliothek (`http.server`, `ssl`, `sqlite3`, `urllib.request`, `secrets`, `hashlib`), `tzdata`, neu `cryptography` (nur für das selbstsignierte Zertifikat; Plan 5 nutzt es für signierte Paketstände), pytest.

**Spec:** `docs/superpowers/specs/2026-12-05-proxmox-migrator-teilprojekt-1-design.md` (Abschnitte 3.2, 7.1 „Mehrere Admins“, 7.6, 7.7, 7.8, 9). Fahrplan: `docs/superpowers/plans/2026-12-05-teilprojekt-1-fahrplan.md`, Zeile 2. Schreibtisch-Befunde D2/D3: `docs/superpowers/findings/2026-12-phase0-befunde.md`.

## Entscheidungen, die die Spec der Umsetzung überlässt

| Frage (Spec) | Entscheidung | Grund |
|---|---|---|
| Authentifizierung der App (9) | **Token pro Admin** (`pmw_…`, 256 Bit), nur als SHA-256 gespeichert, übertragen als `Authorization: Bearer` über TLS mit Fingerabdruck | Erfüllt „eigener Schlüssel pro Admin“ (7.1) ohne eigene CA. Widerruf ist ein Datensatz. mTLS mit selbstsignierten Client-Zertifikaten ist mit `ssl` aus der Standardbibliothek nur umständlich prüfbar. |
| Freischaltung (7.1) | Ein **Einmal-Code** (12 Zeichen Crockford-Base32, 60 Bit, Anzeige `XXXX-XXXX-XXXX`). Erzeugt wird er entweder an der Proxmox-Konsole des Workers (`python -m pmworker enroll-code`, 15 min gültig) oder von einem berechtigten Admin (Einladung, Standard 60 min, höchstens 24 h). | Ein Weg zum Einlösen für beide Fälle. Die Konsole ist der Notweg, wenn kein Admin mehr berechtigt ist. |
| Protokoll App ↔ Worker (9) | HTTPS-REST, JSON, Präfix `/v1`. Fortschritt per Abfrage `GET …/events?after=<id>`. Kein Ereignis-Stream in Plan 2 (YAGNI; die App fragt alle 2–5 s ab). | |
| Monitoring-Format (7.8, D3) | PRTG-Sensor **„HTTP Data Advanced“** mit dem nativen PRTG-JSON. Es gibt **feste Kanäle**, weil PRTG Kanäle nicht wieder entfernt. Der Zustand jedes Plans steht im Feld `text`. | Befund D3 |
| Anmeldung PRTG | Eigenes **Monitoring-Token** (`pmm_…`). Es wird angenommen als `Authorization: Bearer <token>` oder als HTTP-Basic mit beliebigem Benutzernamen und dem Token als Passwort. | Ob Bearer per Header-Feld in PRTG geht, ist laut Befund D3 unbestätigt; Basic-Auth wird sicher unterstützt. |
| Teams-Weg (7.8, D2) | Workflows-Webhook, Auslöser „Anyone“. Die Adresse ist undurchsichtig: nur `https`, keine Host-Liste. Die Nutzlast ist eine Adaptive Card 1.2. | Befund D2: klassische Webhooks sind seit Mai 2026 abgeschaltet; die Hosts der Adressen ändern sich. |
| Daten-Verzeichnis | `state.sqlite`, `admins.sqlite`, `tls/worker.crt`, `tls/worker.key`, `teams-webhook.url`, `profile.json` | Liegt in Plan 5 auf der Daten-Festplatte |

## Global Constraints

- Python 3.12. Neue Laufzeit-Abhängigkeit nur `cryptography`, gepinnt samt transitiven Paketen in `requirements.txt`.
- Alle Texte an Admins (API-Fehler, Ereignisse, Alarme, Teams, CLI) sind deutsch und schreiben Umlaute aus.
- Zugangsdaten werden **nicht fest eingetragen**, sondern **vom Admin eingegeben** (3.2). Sie liegen **nur im Arbeitsspeicher** und stehen nie in Kundenprofilen, Plänen, Dateien, Logs oder Berichten.
- Folgende Werte erscheinen nie in Logs, Store, Ereignissen, Alarmen, Ausnahmetexten oder API-Antworten: Werte von Zugangsdaten, Admin-Token, Monitoring-Token, Freischaltcodes und die Teams-Adresse. Ausnahme: Ein Token oder Code wird **genau einmal** an den zurückgegeben, der ihn erzeugt hat.
- Kein `exc_info`, keine Stacktraces im Log (Regel aus Plan 1).
- „**Jeder Admin hat eine eigene Identität am Worker** (eigener Schlüssel, kein geteilter Worker-Schlüssel).“ (7.1)
- „Das Protokoll hält fest, **wer** einen Plan gestartet (und damit die Eingriffe an der Quellseite genehmigt) und wer Zugangsdaten eingegeben hat.“ (7.1)
- „Zugangsdaten gehören zum **Plan**, nicht zum Admin: Wer sie eingibt, stellt sie diesem Plan zur Verfügung. Ein anderer Admin kann den Plan damit starten, sieht die Werte aber nie.“ (7.1)
- „Die Teams-Webhook-Adresse wird **auf der Platte des Workers** gespeichert … Sie wird geschützt abgelegt und nie angezeigt oder protokolliert.“ (7.8)
- „Der Endpunkt gibt nichts über Zugangsdaten preis.“ (7.8)
- Alarmversand blockiert und bricht nie einen Umzug (Plan 1). Teams-Versand hat ein Zeitlimit.
- TLS mindestens 1.2. Der Fingerabdruck ist SHA-256 über das DER-Zertifikat, als Großbuchstaben-Hex mit `:` (Format wie Proxmox).
- Testbefehl `.venv\Scripts\python.exe -m pytest -q`. Ende jeder Aufgabe: alles grün, **nichts übersprungen**. Plattformabhängiges (Dateirechte) wird über Monkeypatch geprüft, nicht über `skipif`.

## Review Focus

1. **Zwei Admins handeln gleichzeitig am selben Plan, oder ein Admin bricht ab, während der Scheduler übergibt.** Genau einer gewinnt, der andere bekommt 409. Die Engine startet nie einen Plan, der inzwischen CANCELLED ist. Abgedeckt in Task 3 und Task 4.
2. **Geheimnisse in Fehlerpfaden.** Kaputtes JSON, ein unbekannter Schlüssel mit Wert oder ein Teams-Fehler darf den Wert weder in der Antwort noch im Log zeigen. Abgedeckt in Task 5, 7 und 8.
3. **Teams ist langsam, nicht erreichbar oder drosselt (429).** Die Engine läuft unverzögert weiter. Ausfälle zählen im PRTG-Kanal „Alarmversand fehlgeschlagen“. Abgedeckt in Task 5 und 6.
4. **Raten von Freischaltcodes und Tokens; widerrufene Tokens.** Nach 5 Fehlversuchen in 10 min ist das Einlösen 10 min gesperrt. Ein widerrufenes Token wird sofort abgelehnt. Abgedeckt in Task 2 und 7.
5. **Neustart und beschädigtes Schlüsselpaar.** Ein Neustart behält den Fingerabdruck. Fehlt nur eine der beiden Dateien oder passen sie nicht zusammen, startet der Worker nicht und sagt, was zu tun ist. Er erzeugt nicht still ein neues Paar. Abgedeckt in Task 1.

---

### Task 1: TLS-Zertifikat und private Dateien

**Files:**
- Create: `src/pmworker/files.py`, `src/pmworker/tls.py`
- Modify: `requirements.txt` (`cryptography` plus transitive Pakete, exakt gepinnt)
- Test: `tests/worker/test_tls.py`

**Interfaces:**
- Produces:
  - `write_private(path: Path, data: bytes) -> None` schreibt atomar: Temp-Datei daneben mit `os.open(tmp, O_WRONLY|O_CREAT|O_TRUNC, 0o600)`, dann `fsync` und `os.replace`. Legt das Elternverzeichnis an.
  - `@dataclass(frozen=True) TlsMaterial(cert_path: Path, key_path: Path, fingerprint: str)`
  - `class TlsError(Exception)`
  - `ensure_tls(directory: Path, common_name: str = "pmworker") -> TlsMaterial`
  - `fingerprint_of(cert_der: bytes) -> str`
  - `server_context(material: TlsMaterial) -> ssl.SSLContext`

- [ ] **Step 1: `cryptography` installieren und pinnen.** Führe `.venv/Scripts/python.exe -m pip install cryptography` aus. Trage danach die installierten Versionen von `cryptography`, `cffi` und `pycparser` aus `pip freeze` exakt (`==`) in `requirements.txt` ein.

- [ ] **Step 2: Failing Tests in `tests/worker/test_tls.py`**

```python
FP = re.compile(r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")

def test_first_call_creates_pair_and_fingerprint(tmp_path):
    m = ensure_tls(tmp_path / "tls")
    assert m.cert_path.exists() and m.key_path.exists()
    assert FP.match(m.fingerprint)
    der = ssl.PEM_cert_to_DER_cert(m.cert_path.read_text())
    assert m.fingerprint == fingerprint_of(der)

def test_key_is_written_private(tmp_path, monkeypatch):   # monkeypatch os.open, record (path, flags, mode)
    ...
    assert any(str(p).endswith(".key.tmp") or "key" in str(p) and mode == 0o600 for p, _, mode in calls)

def test_second_call_keeps_pair_and_fingerprint(tmp_path):    # same fingerprint, cert/key bytes unchanged
def test_only_cert_present_refuses_without_writing(tmp_path):  # TlsError, message contains "löschen", key still absent
def test_key_of_other_pair_refuses(tmp_path):                  # key from a second ensure_tls dir copied over -> TlsError
def test_server_context_loads_and_requires_tls12(tmp_path):    # ctx.minimum_version == ssl.TLSVersion.TLSv1_2
```

- [ ] **Step 3: Ausführen.** Befehl: `.venv/Scripts/python.exe -m pytest tests/worker/test_tls.py -q`. Erwartet: FAIL (ImportError).

- [ ] **Step 4: `files.py` und `tls.py` umsetzen.**
  - **Schlüssel und Zertifikat:** EC-Schlüssel P-256 (`ec.SECP256R1`), selbstsigniert, SHA-256. Gültig ab jetzt minus 1 Tag bis plus 3650 Tage. SAN ist `DNSName(common_name)`. Dateien im PEM-Format; der Schlüssel unverschlüsselt über `write_private`, das Zertifikat ebenfalls über `write_private`.
  - **Fall: beide Dateien vorhanden.** Laden. Der öffentliche Schlüssel muss zum Zertifikat passen.
  - **Fall: nur eine Datei vorhanden, ungültig oder unpassend.** `TlsError` mit dem Text: „TLS-Schlüssel und Zertifikat in {directory} fehlen teilweise oder passen nicht zusammen. Beide Dateien löschen, um ein neues Paar zu erzeugen – der Fingerabdruck ändert sich dann und jede Steuer-App muss ihn neu bestätigen.“
  - **`server_context`:** `ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)`, `minimum_version = TLSv1_2`, dann `load_cert_chain`.

- [ ] **Step 5: Ausführen.** Erwartet: PASS. Danach die ganze Suite: alles grün, nichts übersprungen.

- [ ] **Step 6: Commit** (nur mit Freigabe): `feat(worker): TLS-Schlüsselpaar mit Fingerabdruck`

---

### Task 2: Admin-Register (Identitäten, Freischaltcodes, Monitoring-Token)

**Files:**
- Create: `src/pmworker/admins.py`
- Test: `tests/worker/test_admins.py`

**Interfaces:**
- Consumes: `Clock` (`pmworker.clock`), `FakeClock` (`tests/fakes.py`)
- Produces:
  - `@dataclass(frozen=True) AdminIdentity(admin_id: str, name: str)`
  - `@dataclass(frozen=True) AdminInfo(admin_id: str, name: str, created_at: datetime, created_by: str, revoked_at: datetime | None)`
  - `class EnrollmentError(Exception)`, `class EnrollmentLocked(Exception)`
  - Konstanten:
    - `CONSOLE = "Konsole"`
    - `CONSOLE_CODE_TTL = timedelta(minutes=15)`
    - `INVITE_TTL_DEFAULT = timedelta(minutes=60)`
    - `INVITE_TTL_MAX = timedelta(hours=24)`
    - `MAX_FAILURES = 5`
    - `FAILURE_WINDOW = LOCKOUT = timedelta(minutes=10)`
  - `class AdminRegistry(path: Path, clock: Clock)` mit diesen Methoden:
    - `create_code(created_by: str, ttl: timedelta) -> tuple[str, datetime]`. Liefert den Code in der Form `XXXX-XXXX-XXXX` und `expires_at`. `ttl` größer als `INVITE_TTL_MAX` oder kleiner/gleich 0 → `ValueError`.
    - `redeem(code: str, name: str) -> tuple[AdminIdentity, str]`. Liefert die Identität und das Token `pmw_…`.
    - `authenticate(token: str) -> AdminIdentity | None`
    - `list_admins() -> list[AdminInfo]`
    - `revoke(admin_id: str) -> None`. Unbekannte ID → `KeyError`.
    - `has_admins() -> bool`
    - `set_monitoring_token() -> str`. Liefert `pmm_…` und ersetzt ein vorheriges Token.
    - `check_monitoring_token(token: str) -> bool`
    - `close() -> None`

- [ ] **Step 1: Failing Tests**

```python
def test_console_code_enrolls_first_admin(registry):
    code, expires = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}", code)
    ident, token = registry.redeem(code, "Mae")
    assert token.startswith("pmw_") and registry.authenticate(token) == ident
    assert registry.list_admins()[0].created_by == CONSOLE

def test_code_is_single_use(registry)                       # second redeem -> EnrollmentError
def test_expired_code_refused(registry, clock)              # advance 16 min -> EnrollmentError
def test_code_input_is_normalized(registry)                 # lower case, spaces, without dashes, "O"->"0", "I"/"L"->"1" accepted
def test_wrong_codes_lock_out_after_five(registry, clock):
    for _ in range(5):
        with pytest.raises(EnrollmentError): registry.redeem("AAAA-AAAA-AAAA", "x")
    good, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentLocked): registry.redeem(good, "Mae")
    clock.advance(timedelta(minutes=10, seconds=1)); registry.redeem(good, "Mae")
def test_taken_name_refused_without_consuming_code(registry) # "mae" vs existing "Mae" -> EnrollmentError("… vergeben"); same code then works with "Kim"
def test_invalid_names_refused(registry)                     # "", 65 chars, "a\nb" -> EnrollmentError; code not consumed
def test_revoked_token_rejected_immediately(registry)
def test_revoked_name_stays_taken(registry)
def test_nothing_secret_on_disk(registry, tmp_path):         # raw bytes of admins.sqlite contain neither the token nor the code (with or without dashes)
def test_monitoring_token_replaces_previous_and_is_not_an_admin_token(registry)
def test_error_message_is_the_same_for_unknown_used_expired(registry, clock)
```

- [ ] **Step 2: Ausführen.** Befehl: `.venv/Scripts/python.exe -m pytest tests/worker/test_admins.py -q`. Erwartet: FAIL.

- [ ] **Step 3: `admins.py` umsetzen.**
  - **Speicherung:** Eigene SQLite-Datei im WAL-Modus mit Lock, Muster wie `Store`. Tabellen:
    - `admins(admin_id TEXT PK, name TEXT, name_key TEXT UNIQUE, token_hash TEXT UNIQUE, created_at, created_by, revoked_at)`
    - `codes(code_hash TEXT PK, created_at, expires_at, created_by, used_at, used_by)`
    - `monitoring(id INTEGER PK CHECK (id = 1), token_hash)`
    - `schema_version`
  - **Hashing:** Alle Hashes sind `sha256(...).hexdigest()`. Für Codes wird die normalisierte Form ohne Bindestriche gehasht.
  - **Werte:**
    - `admin_id = secrets.token_hex(8)`
    - Admin-Token: `"pmw_" + secrets.token_urlsafe(32)`
    - Monitoring-Token: `"pmm_" + secrets.token_urlsafe(32)`
  - **Namen:** werden getrimmt, 1–64 Zeichen, keine Steuerzeichen. `name_key` ist `name.casefold()` und bleibt nach einem Widerruf belegt.
  - **Ablauf von `redeem`** unter einem Lock und in einer Transaktion:
    1. Sperre prüfen; bei aktiver Sperre `EnrollmentLocked`.
    2. Namensformat prüfen.
    3. Code prüfen. Ist er ungültig, Fehlversuch zählen und `EnrollmentError("Freischaltcode ungültig, abgelaufen oder schon benutzt.")` auslösen.
    4. Namen auf Eindeutigkeit prüfen. Ist er vergeben: `EnrollmentError("Name bereits vergeben.")`. Das ist kein Fehlversuch, und der Code bleibt gültig.
    5. Code verbrauchen mit `UPDATE … WHERE used_at IS NULL AND expires_at > now`. Bei `rowcount` 0: wie in Schritt 3.
    6. Admin einfügen.
  - **Fehlversuche:** Die Liste der Zeitpunkte steht nur im RAM (ein Neustart setzt sie zurück, gewollt). Sie gilt global, nicht pro Quelle, weil alle Zugriffe über dasselbe VPN-NAT kommen.

- [ ] **Step 4: Ausführen.** Erwartet: PASS. Danach die ganze Suite.

- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): Admin-Register mit Freischaltcodes`

---

### Task 3: Store-Erweiterungen, Compare-and-Set in Engine und Scheduler

Schließt die Ledger-Punkte aus Plan 1:
- R43-Wettlauf (Compare-and-Set)
- Scheduler-Hook zum Vergessen
- `started_at` beim Umplanen zurücksetzen
- VM-Rücksetzen (R28)

**Files:**
- Modify: `src/pmworker/store.py`, `src/pmworker/alerts.py`, `src/pmworker/engine.py` (`_run`, `_enter_running`), `src/pmworker/scheduler.py` (`_handle`, `_transition`, neu `forget`)
- Test: `tests/worker/test_store.py`, `tests/worker/test_engine.py`, `tests/worker/test_scheduler.py`, `tests/worker/test_alerts.py`

**Interfaces:**
- Produces, Store:
  - `transition_plan(plan_id: str, allowed_from: Collection[PlanState], to: PlanState) -> bool`. Ein atomares `UPDATE … WHERE state IN (…)`. Bei unbekanntem Plan `KeyError`.
  - `clear_started(plan_id: str) -> None`
  - `vm_states(plan_id: str) -> dict[str, VmState]`
  - `step_records(plan_id: str) -> dict[tuple[str, StepName], StepRecord]`
  - `reset_vm(plan_id: str, vm_key: str) -> None`. In einer Transaktion: alle `steps`-Zeilen der VM löschen und den VM-Zustand auf `PENDING` setzen.
  - `events_since(plan_id: str, after_id: int, limit: int) -> list[tuple[int, Event]]`
  - `last_progress_at(plan_id: str) -> datetime | None`. Der späteste Wert aus `events.at`, `steps.started_at` und `steps.finished_at`, in Python als `datetime` verglichen.
- Produces, Alerts: `emit_after_writes` liefert jetzt ein Objekt mit `skip() -> None`. Wird `skip()` aufgerufen und der Block endet ohne Ausnahme, geht **kein** Alarm raus. Mit Ausnahme gilt weiter R42: Der Alarm geht mit Vermerk raus.
- Produces, Scheduler: `forget(plan_id: str) -> None`. Thread-sicher: `_handed_off` wird mit einem Lock geschützt.

- [ ] **Step 1: Failing Tests**

```python
# test_store.py
def test_transition_plan_only_from_allowed_states(store)   # SCHEDULED->RUNNING True; again from {SCHEDULED} False, state stays RUNNING
def test_transition_plan_unknown_plan_raises_keyerror(store)
def test_reset_vm_drops_steps_and_sets_pending(store)       # other VM's steps untouched
def test_events_since_pages_by_id(store)                    # ids ascending, after_id exclusive, limit respected
def test_last_progress_at_takes_latest_of_events_and_steps(store, clock)
def test_clear_started(store)

# test_alerts.py
def test_skip_suppresses_alert_when_block_succeeds()
def test_skip_does_not_suppress_alert_when_block_raises()    # R42 unchanged: alert with STORE_WRITE_FAILED_NOTE

# test_engine.py
def test_engine_does_not_start_a_plan_cancelled_meanwhile():
    # store wrapper: plan_state() returns SCHEDULED once, stored state is CANCELLED
    assert engine.run("plan-1") == PlanState.CANCELLED
    assert sink.events() == [] and no step ran and started_at is None

# test_scheduler.py
def test_transition_lost_to_admin_writes_no_event_and_no_alert()  # stored state changed to CANCELLED between list_plans and _transition
def test_forget_lets_a_waiting_plan_be_handed_off_again()          # hand-off WAITING, engine returns WAITING, credentials entered, forget -> next tick hands off again
```

- [ ] **Step 2: Ausführen.** Erwartet: FAIL.

- [ ] **Step 3: Umsetzen.**
  - **Engine:** `_run` gibt den gelesenen `state` an `_enter_running(plan, from_state)` weiter. Dort wird `set_plan_state(…, RUNNING)` durch `transition_plan(plan_id, {from_state}, RUNNING)` ersetzt, innerhalb von `emit_after_writes`. Gibt `transition_plan` `False` zurück:
    - `skip()` aufrufen
    - Warnung loggen: „Plan {id} hat seinen Zustand inzwischen geändert, Start entfällt.“
    - `_run` gibt `store.plan_state(plan_id)` zurück, ohne `mark_started` und ohne VM
  - **Scheduler:** `_transition` bekommt `from_state` aus `_handle` beziehungsweise `_miss_stale_hand_off` und nutzt `transition_plan`. Bei `False`: `skip()`, kein Ereignis und kein Eintrag in `changed`.

- [ ] **Step 4: Ausführen.** Erwartet: PASS. Die ganze Suite muss grün sein, **auch alle Tests aus Plan 1 unverändert**. Ein roter Alt-Test ist eine Aussage: erst melden, nicht anpassen.

- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): Compare-and-Set für Planzustände`

---

### Task 4: Plan-Kommandos und Kundenprofil-Ablage

**Files:**
- Create: `src/pmworker/commands.py`, `src/pmworker/profile_store.py`
- Test: `tests/worker/test_commands.py`, `tests/worker/test_profile_store.py`

**Interfaces:**
- Consumes:
  - Store-Methoden aus Task 3
  - `AdminIdentity` (Task 2)
  - `validate_plan`, `profile_to_dict` und `profile_from_dict` (`pmcore.models`)
  - `CredentialVault`
- Produces:
  - `class ProfileStore(path: Path)` mit:
    - `load() -> CustomerProfile | None`
    - `save(profile: CustomerProfile) -> None` (atomar über eine Temp-Datei und `os.replace`)
    - `lookup(customer_id: str) -> CustomerProfile`. Bei fehlendem Profil oder fremdem Kunden `KeyError`. Wird als `profile_lookup` an die Engine gegeben.
  - `class CommandError(Exception)` mit `status: int`. Unterklassen:
    - `NotFound` (404)
    - `Conflict` (409)
    - `Invalid` (422, mit `errors: list[str]`)
  - `class PlanCommands(store, vault, profiles: ProfileStore, forget: Callable[[str], None], start_plan: Callable[[str], None], log, steps_available: bool)` mit:
    - `save_plan(plan: MigrationPlan, actor: AdminIdentity) -> PlanState`
    - `schedule(plan_id: str, actor) -> PlanState`
    - `enter_credentials(plan_id: str, values: Mapping[str, str], actor) -> list[str]`
    - `resume(plan_id: str, actor) -> PlanState`
    - `reset_vm(plan_id: str, vm_key: str, actor) -> None`
    - `cancel(plan_id: str, actor) -> PlanState`
  - Konstanten:
    - `EDITABLE = {DRAFT, SCHEDULED, WAITING_FOR_CREDENTIALS, START_MISSED}`
    - `CANCELLABLE = {DRAFT, SCHEDULED, WAITING_FOR_CREDENTIALS, HALTED, PAUSED_WINDOW_END, START_MISSED}`
    - `RESUMABLE = {HALTED, PAUSED_WINDOW_END}`

Regeln, jeweils mit einem Ereignis und `actor=actor.name`:

| Kommando | Erlaubt wenn | Wirkung | Ereignis `kind` / Text |
|---|---|---|---|
| `save_plan` | Plan neu, oder Zustand ∈ `EDITABLE` und `started_at is None`. `validate_plan` leer. `plan.customer_id` = Profil-Kunde, falls ein Profil gespeichert ist. | `transition_plan(→DRAFT)` (bei neuem Plan `save_plan(DRAFT)`), dann `store.save_plan(plan, DRAFT)` und `forget` | `plan_saved` / „Plan gespeichert von {name}.“ |
| `schedule` | `steps_available`. Profil vorhanden. Zustand ∈ {DRAFT, START_MISSED}. | `transition_plan(→SCHEDULED)`, `clear_started`, `forget` | `plan_scheduled` / „Plan eingeplant von {name}: Eingriffe an der Quellseite genehmigt.“ |
| `enter_credentials` | Zustand ∉ {DONE, CANCELLED}. Jeder Schlüssel ∈ `plan.required_credentials`. Kein Wert leer. | `vault.put(…, entered_by=name)`, `forget` | `credentials_entered` / „Zugangsdaten eingegeben von {name}: {schlüssel, sortiert}.“ |
| `resume` | Zustand ∈ `RESUMABLE`. Keine VM in FAILED oder NEEDS_ADMIN. | `start_plan(plan_id)` | `plan_resume_requested` / „Fortsetzen angefordert von {name}.“ |
| `reset_vm` | Zustand ≠ RUNNING. VM gehört zum Plan. VM-Zustand ∈ {FAILED, NEEDS_ADMIN}. | `store.reset_vm` | `vm_reset` / „VM {vm_key} zurückgesetzt von {name}: beginnt beim Fortsetzen von vorn. Reste früherer Versuche auf der Proxmox-Seite vorher prüfen.“ |
| `cancel` | Zustand ∈ `CANCELLABLE` | `transition_plan(→CANCELLED)`, `vault.clear`, `forget` | `plan_cancelled` / „Plan abgebrochen von {name}.“ |

Fehlertexte:
- Laufender Plan beim Abbrechen: „Ein laufender Plan kann in dieser Version nicht abgebrochen werden.“
- `schedule` ohne Schritte: „Diese Worker-Version enthält noch keine Migrationsschritte (folgen mit Plan 4).“
- Gestarteter Plan beim Speichern: „Plan wurde schon gestartet und kann nicht mehr geändert werden.“
- Unbekannter Plan: `NotFound("Unbekannter Plan: {id}")`
- Verliert `transition_plan` den Wettlauf: `Conflict("Plan hat inzwischen den Zustand {state}.")`

- [ ] **Step 1: Failing Tests.** Für jede Tabellenzeile mindestens ein Test „erlaubt“ und ein Test „abgelehnt“. Dazu:

```python
def test_credentials_values_never_in_events_or_errors(cmds, store):
    with pytest.raises(Invalid) as e: cmds.enter_credentials("plan-1", {"unbekannt": "S3cr3t-X"}, MAE)
    assert "S3cr3t-X" not in str(e.value) and all("S3cr3t-X" not in ev.message for ev in store.events("plan-1"))
def test_other_admin_can_schedule_with_credentials_entered_by_first(cmds, vault)   # vault.entered_by == "Mae", event actor of schedule == "Kim"
def test_schedule_clears_stale_started_at_and_forgets(cmds, store, forgotten)
def test_cancel_racing_schedule_one_wins(cmds, store)     # two threads, Barrier; exactly one Conflict
def test_reset_vm_requires_failed_or_needs_admin(cmds)
def test_profile_store_roundtrip_and_lookup_mismatch(tmp_path)
```

- [ ] **Step 2: Ausführen.** Erwartet: FAIL.
- [ ] **Step 3: Umsetzen.**
- [ ] **Step 4: Ausführen.** Erwartet: PASS. Danach die ganze Suite.
- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): Admin-Kommandos für Pläne`

---

### Task 5: Teams-Sender, Adressablage, Systemgeheimnisse im Tresor

**Files:**
- Create: `src/pmworker/teams.py`
- Modify: `src/pmworker/vault.py`
- Test: `tests/worker/test_teams.py`, `tests/worker/test_vault.py`

**Interfaces:**
- Produces, Tresor:
  - `CredentialVault.put_system(key: str, value: str) -> None`
  - `CredentialVault.remove_system(key: str) -> None`
  - `redact` schwärzt auch Systemwerte. `clear(plan_id)` lässt sie stehen.
- Produces, Teams:
  - `TEAMS_URL_FILE = "teams-webhook.url"`
  - `class TeamsError(Exception)`. Texte enthalten nie die Adresse.
  - `validate_webhook_url(url: str) -> None`. Bei Fehler `ValueError`, ohne die Adresse im Text. Regeln: Schema `https`, Host vorhanden, höchstens 4096 Zeichen, kein Leer- oder Steuerzeichen.
  - `class TeamsSettings(path: Path, vault: CredentialVault)` mit:
    - `load() -> None`
    - `save(url: str) -> None` (über `write_private`)
    - `clear() -> None`
    - `url() -> str | None`
    - `configured() -> bool`

    Jede gesetzte Adresse wird als Systemgeheimnis registriert. Dazu zählen `teams_webhook_url` und der Wert des Query-Parameters `sig`, falls vorhanden.
  - `build_card(alert: Alert) -> dict` und `build_test_card() -> dict`
  - `post_json(url: str, body: bytes, timeout_s: float) -> int`. Gibt den HTTP-Status zurück, auch bei `HTTPError`. Bei `URLError` oder Timeout `TeamsError("Teams nicht erreichbar ({Typname}).")`.
  - `class TeamsSink(settings, log, post=post_json, timeout_s=10.0, queue_size=200, min_interval_s=1.0, max_attempts=3, sleep=time.sleep)` mit:
    - `send(alert) -> None`. Nie blockierend.
    - `start()` und `stop(timeout_s: float = 5.0)`
    - `failures: int`. Verworfene plus nicht zugestellte Meldungen seit dem Start.
    - `send_test() -> int`. Ein synchroner Versuch, gibt den Status zurück.

Nutzlast (Befund D2; `"type"` und `"contentType"` exakt):

```json
{"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": null,
  "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.2",
    "body": [
      {"type": "TextBlock", "text": "<Titel>", "weight": "Bolder", "size": "Medium", "wrap": true},
      {"type": "FactSet", "facts": [{"title": "Kunde", "value": "…"}, {"title": "Plan", "value": "…"},
                                    {"title": "VM", "value": "…"}, {"title": "Schritt", "value": "…"}]},
      {"type": "TextBlock", "text": "<Meldung, höchstens 4000 Zeichen>", "wrap": true}]}}]}
```

- **Fakten:** VM und Schritt nur, wenn sie gesetzt sind. Die Meldung wird nach 4000 Zeichen mit „…“ abgeschnitten. Die Nutzlast bleibt damit weit unter der Grenze von 28 KB.
- **Titel je `AlertEvent`:**
  - PLAN_STARTED „Plan gestartet“
  - PLAN_FINISHED „Plan fertig“
  - VM_FAILED „VM fehlgeschlagen“
  - SOURCE_RESTARTED „Alte VM wieder gestartet“
  - PLAN_HALTED „Plan angehalten“
  - WAITING_FOR_CREDENTIALS „Worker wartet auf Zugangsdaten“
  - START_MISSED „Start verpasst“
  - STEP_TIMEOUT „Schritt über Zeitlimit“
  - Testkarte: Titel „Testnachricht vom Proxmox-Migrator-Worker“, keine Fakten.
- **Versand:** ein eigener Thread pro Sink, höchstens eine Nachricht pro `min_interval_s` (Teams drosselt ab 4/s).
  - **2xx:** zugestellt.
  - **429 oder ≥ 500:** erneut versuchen nach `sleep(2 ** attempt)`, höchstens `max_attempts` Versuche.
  - **Sonstiger Status oder `TeamsError`:** `failures += 1` und ein Log-Eintrag ohne Adresse: „Teams-Nachricht nicht zugestellt: HTTP {status}“ bzw. „… ({Typname})“.
  - **Volle Warteschlange:** Meldung verwerfen, `failures += 1`, Warnung loggen.
  - **Nicht konfiguriert:** `send` tut nichts. Teams ist optional, dann bleibt das Monitoring.

- [ ] **Step 1: Failing Tests**

```python
def test_vault_redacts_system_secret_and_clear_keeps_it()
def test_card_matches_workflows_schema_for_vm_failed()      # exact keys/values above, facts order Kunde, Plan, VM, Schritt
def test_card_omits_vm_and_step_when_absent()
def test_url_stored_private_and_registered_as_secret(tmp_path, monkeypatch)  # os.open mode 0o600; vault.redact(url) == "***"; redact("…sig=<sig>…") hides sig
def test_invalid_url_message_does_not_contain_url()         # "http://…", "https://x y", "" -> ValueError without the input text
def test_send_never_blocks_when_post_hangs()                # post sleeps 5 s; 300 sends return in < 0.5 s; failures counts drops
def test_retries_on_429_then_succeeds()                     # post returns 429, 429, 202 -> sleep called with 2, 4; failures == 0
def test_gives_up_after_max_attempts_and_counts_failure()
def test_unreachable_teams_logged_without_url(caplog)       # post raises TeamsError; log has no "https://", no sig
def test_not_configured_sends_nothing()
def test_send_test_returns_status()
```

- [ ] **Step 2: Ausführen.** Erwartet: FAIL.
- [ ] **Step 3: Umsetzen.**
- [ ] **Step 4: Ausführen.** Erwartet: PASS. Danach die ganze Suite.
- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): Teams-Sender über Workflows-Webhook`

---

### Task 6: Zustand für PRTG

**Files:**
- Create: `src/pmworker/health.py`
- Test: `tests/worker/test_health.py`

**Interfaces:**
- Consumes: `Store.list_plans`, `vm_states` und `last_progress_at` (Task 3)
- Produces: `prtg_status(store: Store, version: str, package_set: str | None, teams_failures: int, now: datetime) -> dict`

Feste Kanäle in dieser Reihenfolge. Namen exakt; `limitmode: 1` nur dort, wo eine Grenze steht:

| Kanal | Wert | Einheit | Grenze |
|---|---|---|---|
| `Pläne laufend` | Anzahl RUNNING | `Count` | – |
| `Pläne wartend auf Zugangsdaten` | Anzahl WAITING_FOR_CREDENTIALS | `Count` | `limitmaxwarning: 0`, `limitwarningmsg: "Plan wartet auf Zugangsdaten"` |
| `Pläne angehalten` | Anzahl HALTED + PAUSED_WINDOW_END | `Count` | `limitmaxerror: 0`, `limiterrormsg: "Plan angehalten"` |
| `Start verpasst` | Anzahl START_MISSED | `Count` | `limitmaxerror: 0`, `limiterrormsg: "Start verpasst"` |
| `VMs mit Admin-Bedarf` | VMs in FAILED oder NEEDS_ADMIN, in Plänen außer DONE und CANCELLED | `Count` | `limitmaxerror: 0`, `limiterrormsg: "VM braucht einen Admin"` |
| `Minuten seit letztem Fortschritt` | das Maximum über RUNNING-Pläne von `floor((now - last_progress_at) / 60 s)`, sonst 0 | `Custom`, `customunit: "min"` | – (Grenze setzt der Admin in PRTG; lange Übertragungen sind normal) |
| `Alarmversand fehlgeschlagen` | `teams_failures` | `Count` | `limitmaxwarning: 0`, `limitwarningmsg: "Teams-Alarm nicht zugestellt"` |

- **`text`:** `"Worker {version}, Paketstand: {package_set or 'keiner'}"`, danach für jeden Plan außer DONE und CANCELLED `"; {plan_id}: {state}"`. Das Zeichen `#` wird entfernt, weil PRTG dort abschneidet. Höchstens 2000 Zeichen, gekürzt mit „…“.
- **Fehlerfall:** Wirft der Store beim Lesen eine Ausnahme, lautet die Antwort `{"prtg": {"error": 1, "text": "Zustandsspeicher nicht lesbar ({Typname})"}}`.
- **Ergebnis:** Alle Kanäle stehen unter `{"prtg": {"result": [...], "text": …}}`.

- [ ] **Step 1: Failing Tests**

```python
def test_channels_are_fixed_even_without_plans(store)        # 7 channels, names/order exact, all 0
def test_counts_and_limits(store)                            # one plan per state; limit fields exactly as table
def test_minutes_since_progress_only_for_running(store, clock)
def test_text_lists_open_plans_and_is_capped(store)          # 300 plans -> len(text) <= 2000, no "#"
def test_no_credentials_in_output(store, vault)              # vault holds "S3cr3t"; json.dumps(result) lacks it, lacks credential keys
def test_unreadable_store_reports_error()
```

- [ ] **Step 2–4:** Ausführen (FAIL), umsetzen, ausführen (PASS), danach die ganze Suite.
- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): Zustand im PRTG-Format`

---

### Task 7: API-Kern und Identitäts-Endpunkte

**Files:**
- Create: `src/pmworker/api.py`
- Test: `tests/worker/test_api_admins.py`

**Interfaces:**
- Consumes: `AdminRegistry` (Task 2)
- Produces:
  - `@dataclass(frozen=True) Request(method: str, path: str, query: dict[str, str], headers: dict[str, str], body: bytes)`. Header-Namen sind klein geschrieben.
  - `@dataclass(frozen=True) Response(status: int, body: dict | list | None, headers: dict[str, str] = field(default_factory=dict))`
  - `@dataclass Context(request: Request, params: dict[str, str], actor: AdminIdentity | None)` mit `json() -> dict`. Bei kaputtem Text, falschem UTF-8 oder einem JSON-Wert, der kein Objekt ist, `BadRequest("Anfrage ist kein gültiges JSON-Objekt.")`, ohne Inhalt.
  - `class BadRequest(Exception)`
  - `Route(method: str, pattern: str, handler: Callable[[Context], Response], auth: Literal["admin", "monitoring", "none"])`. Muster mit `{name}`, Segment `[^/]+`.
  - `class Api(routes: Sequence[Route], registry: AdminRegistry, log: logging.Logger)` mit `handle(request: Request) -> Response`. Wirft nie.
  - `admin_routes(registry: AdminRegistry, version: str) -> list[Route]`
  - `error(status: int, message: str, **extra) -> Response`

Abbildung von Fehlern in `Api.handle`, Körper immer `{"error": text}`:

| Fall | Status | Text |
|---|---|---|
| Kein Pfad passt | 404 | „Unbekannter Endpunkt.“ |
| Pfad passt, Methode nicht | 405 | „Methode nicht erlaubt.“ |
| Anmeldung fehlt oder ist ungültig | 401, Header `WWW-Authenticate: Bearer` | „Nicht angemeldet.“ |
| `BadRequest` | 400 | Text der Ausnahme |
| `CommandError` | `.status` | Text der Ausnahme, bei `Invalid` zusätzlich `"errors"` |
| `EnrollmentError` | 403 | Text der Ausnahme |
| `EnrollmentLocked` | 429 | „Zu viele Fehlversuche, bitte in 10 Minuten erneut versuchen.“ |
| Jede andere Ausnahme | 500 | „Interner Fehler.“ Ins Log kommt nur der Typname. |

Anmeldung:
- **`admin`:** `Authorization: Bearer pmw_…` → `registry.authenticate`.
- **`monitoring`:** `Bearer pmm_…` oder `Basic base64(user:pmm_…)` → `check_monitoring_token`. Ein Admin-Token gilt dort nicht.

Endpunkte dieser Aufgabe:

| Methode und Pfad | Auth | Körper → Antwort |
|---|---|---|
| `GET /v1/info` | none | → 200 `{"version", "api": 1}` |
| `POST /v1/enroll` | none | `{"code", "name"}` → 201 `{"admin_id", "name", "token"}` |
| `GET /v1/admins` | admin | → 200 `[{"admin_id", "name", "created_at", "created_by", "revoked": bool}]` |
| `POST /v1/admins/invitations` | admin | `{"ttl_minutes"?}` (1–1440, Standard 60) → 201 `{"code", "expires_at"}`, `created_by` = Name des Admins |
| `DELETE /v1/admins/{admin_id}` | admin | → 204; unbekannt → 404 „Unbekannter Admin.“ |
| `POST /v1/settings/monitoring-token` | admin | → 201 `{"token"}` |

Zeitstempel sind ISO 8601 in UTC.

- [ ] **Step 1: Failing Tests.** Alle Tests rufen `Api.handle` direkt auf, ohne Socket:

```python
def test_info_without_login()
def test_enroll_then_list_admins_with_token()
def test_missing_or_bad_token_is_401_with_header()
def test_revoked_admin_gets_401_on_next_request()
def test_invitation_records_inviter()
def test_bad_json_is_400_without_echo():
    r = api.handle(post("/v1/enroll", b'{"code": "S3cr3t-X",'))
    assert r.status == 400 and "S3cr3t-X" not in json.dumps(r.body)
def test_handler_crash_is_500_and_logs_only_type(caplog)
def test_lockout_is_429()
def test_admin_token_not_accepted_for_monitoring_route()      # route with auth="monitoring" defined in test
def test_basic_auth_with_monitoring_token_accepted()
def test_unknown_path_404_and_wrong_method_405()
```

- [ ] **Step 2–4:** Ausführen (FAIL), umsetzen, ausführen (PASS), danach die ganze Suite.
- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): API-Kern mit Admin-Identitäten`

---

### Task 8: Endpunkte für Pläne, Einstellungen und Monitoring

**Files:**
- Create: `src/pmworker/api_routes.py`
- Test: `tests/worker/test_api_plans.py`

**Interfaces:**
- Consumes:
  - `PlanCommands` und `ProfileStore` (Task 4)
  - `TeamsSettings` und `TeamsSink` (Task 5)
  - `prtg_status` (Task 6)
  - `Route`, `Context`, `Response` und `error` (Task 7)
  - Store-Lesemethoden (Task 3)
- Produces:
  - `plan_routes(commands: PlanCommands, store: Store, vault: CredentialVault, profiles: ProfileStore) -> list[Route]`
  - `settings_routes(teams: TeamsSettings, sink: TeamsSink) -> list[Route]`
  - `monitoring_routes(health: Callable[[], dict]) -> list[Route]`

| Methode und Pfad | Auth | Körper → Antwort |
|---|---|---|
| `GET /v1/profile` | admin | → 200 Profil-Dict oder 404 „Kein Kundenprofil gespeichert.“ |
| `PUT /v1/profile` | admin | Profil-Dict → 204; ungültig → 422 |
| `GET /v1/plans` | admin | → 200 `[{"plan_id", "customer_id", "state", "started_at"}]` |
| `GET /v1/plans/{plan_id}` | admin | → 200 `{"plan": plan_to_dict, "state", "started_at", "vms": {vm_key: {"state", "steps": {step: {"status", "detail", "needs_rework", "data", "started_at", "finished_at"}}}}, "credentials": {key: {"present": bool, "entered_by": name or null}}}` |
| `PUT /v1/plans/{plan_id}` | admin | Plan-Dict (`plan_id` im Körper = Pfad, sonst 400) → 200 `{"state"}` |
| `POST /v1/plans/{plan_id}/schedule`, `/resume`, `/cancel` | admin | → 200 `{"state"}` |
| `POST /v1/plans/{plan_id}/vms/{vm_key}/reset` | admin | → 204 |
| `PUT /v1/plans/{plan_id}/credentials` | admin | `{"values": {key: value}}` → 200 `{"stored": [keys]}`; Werte werden nie zurückgegeben |
| `GET /v1/plans/{plan_id}/events?after=<id>&limit=<1..500, Standard 200>` | admin | → 200 `{"events": [{"id", "at", "kind", "message", "actor"}], "last_id"}` |
| `GET /v1/settings/teams` | admin | → 200 `{"configured": bool}` (nie die Adresse) |
| `PUT /v1/settings/teams` | admin | `{"url"}` → 204; ungültig → 422 ohne Adresse |
| `DELETE /v1/settings/teams` | admin | → 204 |
| `POST /v1/settings/teams/test` | admin | → 200 `{"status": int}`; nicht konfiguriert → 409; `TeamsError` → 502 mit dem Text der Ausnahme |
| `GET /v1/monitoring/prtg` | monitoring | → 200 `health()` |

- **Ungültige Eingaben:** Ein ungültiges Plan- oder Profil-Dict (fehlende Felder, falscher Typ, `ValueError` oder `KeyError` aus `plan_from_dict`/`profile_from_dict`) ergibt 422 „Plan ungültig: {Feld/Grund}“ bzw. „Profil ungültig: …“.
- **Unbekannte Pläne:** Eine `KeyError` aus dem Store bei unbekanntem Plan ergibt 404.

- [ ] **Step 1: Failing Tests.** Durchlauf über `Api.handle` mit echtem Store, Tresor und Kommandos (`steps_available=True`) und `RecordingSink`:

```python
def test_plan_lifecycle_records_actors()      # Mae: PUT plan, PUT credentials; Kim: schedule -> events actors ["Mae","Mae","Kim"], state SCHEDULED
def test_plan_detail_shows_presence_not_values()  # "credentials": {"pve_token": {"present": True, "entered_by": "Mae"}}; secret absent from whole body
def test_credentials_response_never_echoes_values()
def test_events_paging_with_after()
def test_plan_id_mismatch_is_400()
def test_invalid_plan_dict_is_422_with_errors()
def test_conflict_maps_to_409()
def test_teams_settings_never_return_url()       # GET after PUT -> {"configured": True}; url absent everywhere in response
def test_teams_test_endpoint_reports_status()   # sink with fake post -> 202
def test_prtg_route_requires_monitoring_token()
```

- [ ] **Step 2–4:** Ausführen (FAIL), umsetzen, ausführen (PASS), danach die ganze Suite.
- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): API für Pläne, Teams und PRTG`

---

### Task 9: HTTPS-Server

**Files:**
- Create: `src/pmworker/server.py`
- Test: `tests/worker/test_server.py`

**Interfaces:**
- Consumes:
  - `Api`, `Request` und `Response` (Task 7)
  - `TlsMaterial` und `server_context` (Task 1)
- Produces: `class ApiServer(api: Api, material: TlsMaterial, host: str, port: int, log: logging.Logger, max_body: int = 1_048_576, timeout_s: float = 30.0)` mit:
  - `start() -> int`. Gibt den gebundenen Port zurück; `port=0` ist erlaubt.
  - `stop() -> None`

Umsetzung:
- **Server:** `ThreadingHTTPServer` mit `daemon_threads = True`. Das Lausch-Socket wird mit `wrap_socket(…, server_side=True, do_handshake_on_connect=False)` umhüllt. Der Handshake läuft in `setup()` des Handler-Threads unter `timeout_s`, damit ein langsamer Client die Annahme neuer Verbindungen nicht blockiert.
- **Handler:**
  - `do_GET`, `do_POST`, `do_PUT` und `do_DELETE` bauen einen `Request`.
  - `Transfer-Encoding: chunked` → 411 „Content-Length fehlt.“
  - `Content-Length` größer als `max_body` → 413 „Anfrage zu groß.“, ohne den Körper zu lesen.
  - Antwort als JSON mit `Content-Type: application/json; charset=utf-8` und `Cache-Control: no-store`. Bei 204 kein Körper.
- **Verbergen:** `version_string()` liefert `"pmworker"`, ohne Python-Version.
- **Log:** `log_message` und `log_request` werden überschrieben. Pro Anfrage genau eine Zeile: Methode, Pfad **ohne Query**, Status, Dauer in Millisekunden. Nie Header oder Körper.

- [ ] **Step 1: Failing Tests.** Echte TLS-Verbindung auf `127.0.0.1:0` mit einem Schlüsselpaar aus `ensure_tls(tmp_path)`. Der Client nutzt `ssl.create_default_context(cafile=cert)` mit `check_hostname=False`.

```python
def test_info_over_tls_and_peer_fingerprint_matches()   # sha256 of getpeercert(binary_form=True) formatted == material.fingerprint
def test_body_over_limit_is_413()
def test_chunked_body_is_411()
def test_plain_http_gets_no_http_response()             # raw socket sends "GET /v1/info HTTP/1.1": no b"HTTP/1." in reply
def test_access_log_has_no_token_query_or_body(caplog)  # request with Bearer token, ?after=1, body with "S3cr3t"
def test_slow_client_does_not_block_others()            # one raw TCP connection idle; second TLS request answers < 2 s
def test_server_header_hides_python_version()
```

- [ ] **Step 2–4:** Ausführen (FAIL), umsetzen, ausführen (PASS), danach die ganze Suite.
- [ ] **Step 5: Commit** (nur mit Freigabe): `feat(worker): HTTPS-Server mit TLS-Fingerabdruck`

---

### Task 10: Worker-Prozess, Konsolenbefehle, Ende-zu-Ende-Test

**Files:**
- Create: `src/pmworker/worker.py`, `src/pmworker/__main__.py`
- Modify: `CLAUDE.md` (Teststand; Zeilen unter „Fallen“ nur nach Freigabe durch den User)
- Test: `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: alles aus den Tasks 1–9; `recover_after_restart`, `PlanEngine` und `Scheduler` aus Plan 1; `fake_steps`, `FakeRollback` und `make_plan`/`make_profile` aus `tests/fakes.py`
- Produces:
  - `@dataclass(frozen=True) WorkerConfig(data_dir: Path, host: str = "0.0.0.0", port: int = 8443, tick_s: float = 15.0, package_set: str | None = None)`
  - `class Worker(config: WorkerConfig, step_factory: Callable[[VmEntry], Sequence[Step]] | None = None, rollback: RollbackActions | None = None, clock: Clock | None = None)` mit:
    - `start() -> None`
    - `stop() -> None`
    - `port: int`
    - `fingerprint: str`
    - `steps_available` gilt genau dann, wenn `step_factory is not None`.
  - `main(argv: list[str] | None = None) -> int`, Unterbefehle:
    - `serve --data-dir D [--host H] [--port P]`
    - `enroll-code --data-dir D`
    - `fingerprint --data-dir D`

Reihenfolge in `Worker.start()`, verbindlich (Ledger-Punkt aus Plan 1):
1. `ensure_tls`
2. Store mit `vault.redact` und `AdminRegistry` öffnen
3. `ProfileStore`, dann `TeamsSettings.load()`
4. `TeamsSink.start()`
5. `AlertDispatcher([teams_sink], vault.redact, log)` erzeugen
6. **`recover_after_restart` genau einmal**, durch ein Flag pro Prozess geschützt
7. Scheduler-Thread starten: `tick()`, dann `stop_event.wait(tick_s)` in einer Schleife
8. `ApiServer.start()`

Ein Fehler in Schritt 1 oder 2 bricht den Start ab. `main` gibt dann 2 zurück und schreibt die Meldung nach stderr.

`start_plan` ist ein `PlanRunner`: Er startet `engine.run(plan_id)` in einem Daemon-Thread namens `plan-{plan_id}`. Ohne `step_factory` erhält die Engine eine Factory, die `RuntimeError("Migrationsschritte fehlen in dieser Version.")` wirft. `schedule` lehnt aber schon vorher ab (Task 4).

Logging in `main serve`: ein Handler auf stderr (journald) mit `RedactingFilter(vault)`, Format `"%(asctime)s %(levelname)s %(name)s: %(message)s"`.

Ausgabe von `enroll-code`, genau zwei Zeilen:

```
Freischaltcode: XXXX-XXXX-XXXX (gültig bis HH:MM UTC)
Fingerabdruck des Workers: AA:BB:…
```

- [ ] **Step 1: Failing Tests**

```python
def test_recover_runs_once_and_before_first_tick(tmp_path, monkeypatch)   # record call order of recover_after_restart / Scheduler.tick
def test_restart_keeps_fingerprint(tmp_path)
def test_enroll_code_cli_prints_code_and_fingerprint(tmp_path, capsys)
def test_broken_tls_pair_exits_2_with_message(tmp_path, capsys)
def test_schedule_refused_without_steps(tmp_path)                         # Worker without step_factory: POST schedule -> 409
def test_end_to_end_with_fake_steps(tmp_path):
    # Worker(port=0, tick_s=0.05, step_factory=lambda vm: fake_steps(), rollback=FakeRollback()).start()
    # enroll-code via registry -> POST /v1/enroll over TLS -> PUT profile -> PUT plan (window None, one VM)
    # -> PUT credentials -> POST schedule -> poll GET plan until DONE (timeout 10 s)
    # assert actors in events: plan_saved/credentials_entered/plan_scheduled = "Mae"
    # assert the credential value appears nowhere in state.sqlite bytes, captured logs or any response body
```

- [ ] **Step 2–4:** Ausführen (FAIL), umsetzen, ausführen (PASS), danach die ganze Suite. Dazu einmal `--collect-only -q`, um die Gesamtzahl festzuhalten.
- [ ] **Step 5:** In `CLAUDE.md` die Zeile „Stand nach Plan …“ auf den neuen Stand bringen. Dem User Fallen-Zeilen vorschlagen. Kandidaten:
  - „Admin setzt VM zurück → alle Schritte laufen von vorn (`run` ohne `probe`) → Plan-4-Schritte müssen Reste früherer Versuche erkennen (z. B. VMID belegt) und in PRECHECK melden.“
  - „PRTG übernimmt Kanal-Grenzen nur beim Anlegen des Kanals → neue Grenzen in `health.py` wirken bei bestehenden Sensoren nicht.“
- [ ] **Step 6: Commit** (nur mit Freigabe): `feat(worker): Worker-Prozess mit API, Zeitplaner und Konsolenbefehlen`

---

## Bewusst nicht in Plan 2

- **Laufenden Plan abbrechen.** Die Engine hat keinen kooperativen Stopp über VM-Grenzen hinweg. Die API lehnt deshalb mit 409 ab.
- **Ereignis-Stream (SSE).** Abfragen genügt für die App aus Plan 3.
- **Einmaliger Alarm bei `NonexistentLocalTime` (R31).** `validate_plan` weist solche Pläne schon beim Speichern ab (Task 4).
- **Schlüssel-Kollision nach Schwärzung in Schrittdaten.** Vorbestehend und selten; Ledger-Punkt bleibt offen.
- **Offen aus D2/D3, nur im Labor prüfbar:**
  - echte Testnachricht in einen Teams-Kanal
  - Erfolgscode der Workflows-Adresse (202 erwartet)
  - ob PRTG „HTTP Data Advanced“ selbstsignierte Zertifikate annimmt
  - ob PRTG Bearer per Header-Feld sendet

  Eintrag in die Befund-Datei, sobald geprüft.
