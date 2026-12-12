"""Alert events (Teams messages, monitoring). Emitting must never break a migration."""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol

from pmcore.states import StepName


class AlertEvent(StrEnum):
    PLAN_STARTED = "PLAN_STARTED"
    PLAN_FINISHED = "PLAN_FINISHED"
    VM_FAILED = "VM_FAILED"
    SOURCE_RESTARTED = "SOURCE_RESTARTED"
    PLAN_HALTED = "PLAN_HALTED"
    WAITING_FOR_CREDENTIALS = "WAITING_FOR_CREDENTIALS"
    START_MISSED = "START_MISSED"
    STEP_TIMEOUT = "STEP_TIMEOUT"


@dataclass(frozen=True)
class Alert:
    event: AlertEvent
    customer_id: str
    plan_id: str
    vm_key: str | None = None
    step: StepName | None = None
    message: str = ""


class AlertSink(Protocol):
    def send(self, alert: Alert) -> None: ...


# Used if redaction itself fails: the raw text must not reach any sink or log.
_REDACTION_FAILED = "[Meldung unterdrückt: Schwärzung fehlgeschlagen]"
_DETAILS_SUPPRESSED = "(Details unterdrückt)"
# Appended to an alert whose store writes failed (R42): the alert goes out anyway.
STORE_WRITE_FAILED_NOTE = "(Speichern im Zustandsspeicher fehlgeschlagen)"


class AlertAfterWrites:
    """Yielded by ``emit_after_writes``. ``skip()``: the block did not write anything worth an alert."""

    def __init__(self) -> None:
        self.skipped = False

    def skip(self) -> None:
        """No alert if the block ends without an exception; with an exception the alert still goes out (R42)."""
        self.skipped = True


class AlertDispatcher:
    def __init__(
        self,
        sinks: Sequence[AlertSink],
        redact: Callable[[str], str],
        log: logging.Logger,
    ) -> None:
        self._sinks = tuple(sinks)
        self._redact = redact
        self._log = log

    def emit(self, alert: Alert) -> None:
        """Redact the message and deliver to every sink; never raises."""
        try:
            safe = self._redacted(alert)
            for sink in self._sinks:
                try:
                    sink.send(safe)
                except Exception as exc:  # noqa: BLE001 - a sink must not break callers
                    self._log_failure(f"Alarm-Sink {type(sink).__name__} fehlgeschlagen", exc)
        except Exception as exc:  # noqa: BLE001 - last line of defence
            self._log_failure("Alarmversand fehlgeschlagen", exc)

    def redact(self, text: str) -> str:
        """Redact text with the dispatcher's redactor; never raises (placeholder if redaction fails)."""
        try:
            return self._redact(text)
        except Exception:  # noqa: BLE001
            return _DETAILS_SUPPRESSED

    @contextmanager
    def emit_after_writes(self, alert: Alert, log: logging.Logger) -> Iterator[AlertAfterWrites]:
        """Run the store writes of the with-block, then emit ``alert`` (R42).

        An alert never depends on a successful store write: if the block raises, the error is logged
        (redacted, no exc_info), the alert goes out with STORE_WRITE_FAILED_NOTE and the error is re-raised,
        so the caller's existing error handling still applies. If the block called ``skip()`` on the yielded
        object and ended without an exception (e.g. a compare-and-set that lost), no alert goes out.
        """
        handle = AlertAfterWrites()
        failed = True
        try:
            yield handle
            failed = False
        except Exception as exc:
            try:
                log.error(
                    "Speichern im Zustandsspeicher fehlgeschlagen (%s): %s: %s",
                    alert.event, type(exc).__name__, self.redact(str(exc)),
                )
            except Exception:  # noqa: BLE001 - logging must not hide the original error
                pass
            raise
        finally:
            if failed:
                self.emit(replace(alert, message=f"{alert.message} {STORE_WRITE_FAILED_NOTE}".strip()))
            elif not handle.skipped:
                self.emit(alert)

    def _redacted(self, alert: Alert) -> Alert:
        try:
            return replace(alert, message=self._redact(alert.message))
        except Exception as exc:  # noqa: BLE001
            self._log_failure("Schwärzung der Alarmmeldung fehlgeschlagen", exc)
            return replace(alert, message=_REDACTION_FAILED)

    def _log_failure(self, what: str, exc: Exception) -> None:
        # No exc_info: the traceback could carry unredacted text. Only the redacted
        # exception message is logged; if redaction fails, only the exception type.
        try:
            detail = self._redact(str(exc))
        except Exception:  # noqa: BLE001
            detail = _DETAILS_SUPPRESSED
        try:
            self._log.error("%s: %s: %s", what, type(exc).__name__, detail)
        except Exception:  # noqa: BLE001 - logging must not raise either
            pass
