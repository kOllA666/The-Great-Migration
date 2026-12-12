"""In-RAM credential vault. Credentials never touch disk, logs, DB, events or alerts."""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterable


class Secret:
    """Wraps a credential value; repr()/str() never reveal it."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__


class CredentialVault:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: dict[str, dict[str, Secret]] = {}
        self._entered_by: dict[str, dict[str, str]] = {}
        # System secrets (e.g. the Teams webhook URL) belong to no plan: clear(plan_id) leaves them alone.
        self._system: dict[str, Secret] = {}

    def put_system(self, key: str, value: str) -> None:
        """Register a plan-independent secret for redaction (replaces an earlier value of the same key)."""
        with self._lock:
            self._system[key] = Secret(value)

    def remove_system(self, key: str) -> None:
        with self._lock:
            self._system.pop(key, None)

    def put(self, plan_id: str, key: str, value: str, entered_by: str) -> None:
        with self._lock:
            self._secrets.setdefault(plan_id, {})[key] = Secret(value)
            self._entered_by.setdefault(plan_id, {})[key] = entered_by

    def get(self, plan_id: str, key: str) -> Secret:
        with self._lock:
            try:
                return self._secrets[plan_id][key]
            except KeyError:
                raise KeyError(key) from None

    def missing(self, plan_id: str, required: Iterable[str]) -> list[str]:
        with self._lock:
            have = self._secrets.get(plan_id, {})
            return [k for k in required if k not in have]

    def entered_by(self, plan_id: str, key: str) -> str:
        with self._lock:
            try:
                return self._entered_by[plan_id][key]
            except KeyError:
                raise KeyError(key) from None

    def clear(self, plan_id: str) -> None:
        with self._lock:
            self._secrets.pop(plan_id, None)
            self._entered_by.pop(plan_id, None)

    def redact(self, text: str) -> str:
        """Replace every stored value of all plans and all system secrets with ***, longest values first."""
        with self._lock:
            values = {s.reveal() for plan in self._secrets.values() for s in plan.values()}
            values.update(s.reveal() for s in self._system.values())
        # Empty values are skipped: str.replace("", "***") would mangle the whole text.
        for value in sorted((v for v in values if v), key=len, reverse=True):
            text = text.replace(value, "***")
        return text


# Replaces a log message that cannot be formatted (wrong format arguments) or redacted.
_UNLOGGABLE = "[Logmeldung unterdrückt: Formatierung oder Schwärzung fehlgeschlagen]"


class RedactingFilter(logging.Filter):
    """Scrubs vault secrets from the message, the traceback (exc_info) and stack_info. Never raises."""

    def __init__(self, vault: CredentialVault) -> None:
        super().__init__()
        self._vault = vault

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._scrub(record)
        except Exception:  # noqa: BLE001 - nothing unredacted may pass: drop everything but a fixed text
            record.msg = _UNLOGGABLE
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True

    def _scrub(self, record: logging.LogRecord) -> None:
        try:
            message = self._vault.redact(record.getMessage())
        except Exception:  # noqa: BLE001 - e.g. wrong format arguments; the traceback is still scrubbed below
            message = _UNLOGGABLE
        if record.exc_info:
            # Render and redact the traceback now, then drop exc_info so no
            # formatter can render the unredacted exception text later.
            trace = logging.Formatter().formatException(record.exc_info)
            message = f"{message}\n{self._vault.redact(trace)}"
            record.exc_info = None
        elif record.exc_text:
            message = f"{message}\n{self._vault.redact(record.exc_text)}"
        record.exc_text = None
        if record.stack_info:
            record.stack_info = self._vault.redact(record.stack_info)
        record.msg = message
        record.args = ()
