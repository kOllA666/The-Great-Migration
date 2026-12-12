import logging
import threading
from dataclasses import FrozenInstanceError

import pytest
from fakes import RecordingSink

from pmcore.states import StepName
from pmworker.alerts import Alert, AlertDispatcher, AlertEvent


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


def test_sink_failure_log_does_not_leak_secret(caplog):
    class Boom:
        def send(self, alert): raise ConnectionError("auth failed for S3cr3t")
    d = AlertDispatcher([Boom()], redact=lambda t: t.replace("S3cr3t", "***"), log=logging.getLogger("t"))
    d.emit(Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1"))
    assert "S3cr3t" not in caplog.text and "***" in caplog.text


def test_failing_redact_does_not_raise_and_message_is_not_forwarded(caplog):
    def bad_redact(text): raise RuntimeError("vault broken")
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=bad_redact, log=logging.getLogger("t"))
    d.emit(Alert(AlertEvent.VM_FAILED, "kunde-1", "plan-1", message="pw S3cr3t"))
    assert len(sink.alerts) == 1 and "S3cr3t" not in sink.alerts[0].message
    assert "S3cr3t" not in caplog.text


def test_alert_defaults_and_frozen():
    a = Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1")
    assert a.vm_key is None and a.step is None and a.message == ""
    with pytest.raises(FrozenInstanceError):
        a.message = "x"  # type: ignore[misc]


def test_alert_events_match_spec():
    assert {e.name for e in AlertEvent} == {
        "PLAN_STARTED", "PLAN_FINISHED", "VM_FAILED", "SOURCE_RESTARTED",
        "PLAN_HALTED", "WAITING_FOR_CREDENTIALS", "START_MISSED", "STEP_TIMEOUT",
    }


def test_concurrent_emit_delivers_everything():
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=lambda t: t, log=logging.getLogger("t"))
    def work():
        for _ in range(50):
            d.emit(Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1"))
    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads: t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive()
    assert len(sink.alerts) == 400 and set(sink.events()) == {AlertEvent.PLAN_STARTED}


# --- M3: fixed messages with real umlauts; R42 helper -------------------------------------------------------


def test_fixed_messages_use_real_umlauts(caplog):
    def bad_redact(text): raise RuntimeError("vault broken")
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=bad_redact, log=logging.getLogger("t"))
    d.emit(Alert(AlertEvent.VM_FAILED, "kunde-1", "plan-1", message="x"))
    assert sink.alerts[0].message == "[Meldung unterdrückt: Schwärzung fehlgeschlagen]"
    assert "Schwärzung der Alarmmeldung fehlgeschlagen" in caplog.text and "(Details unterdrückt)" in caplog.text
    assert "ue" not in sink.alerts[0].message and "ae" not in sink.alerts[0].message


def test_emit_after_writes_alerts_on_success_and_on_failure(caplog):
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=lambda t: t.replace("S3cr3t", "***"), log=logging.getLogger("t"))
    alert = Alert(AlertEvent.PLAN_HALTED, "kunde-1", "plan-1", message="angehalten")
    with d.emit_after_writes(alert, logging.getLogger("t.writes")):
        pass
    with pytest.raises(OSError):
        with d.emit_after_writes(alert, logging.getLogger("t.writes")):
            raise OSError("disk voll S3cr3t")
    assert [a.message for a in sink.alerts] == [
        "angehalten", "angehalten (Speichern im Zustandsspeicher fehlgeschlagen)",
    ]
    assert "S3cr3t" not in caplog.text and "OSError" in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


# --- Plan 2, Task 3: a with-block whose write did not happen can skip its alert ----------------------


def test_skip_suppresses_alert_when_block_succeeds():
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=lambda t: t, log=logging.getLogger("t"))
    alert = Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1", message="gestartet")
    with d.emit_after_writes(alert, logging.getLogger("t.writes")) as writes:
        writes.skip()
    assert sink.alerts == []
    with d.emit_after_writes(alert, logging.getLogger("t.writes")) as writes:
        pass  # bound but not skipped
    assert [a.message for a in sink.alerts] == ["gestartet"]


def test_skip_does_not_suppress_alert_when_block_raises(caplog):
    sink = RecordingSink(); d = AlertDispatcher([sink], redact=lambda t: t, log=logging.getLogger("t"))
    alert = Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1", message="gestartet")
    with pytest.raises(OSError):
        with d.emit_after_writes(alert, logging.getLogger("t.writes")) as writes:
            writes.skip()
            raise OSError("disk voll")
    assert [a.message for a in sink.alerts] == ["gestartet (Speichern im Zustandsspeicher fehlgeschlagen)"]
    assert all(r.exc_info is None for r in caplog.records)
