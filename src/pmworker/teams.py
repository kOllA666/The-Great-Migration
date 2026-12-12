"""Teams alerts through a Workflows webhook. The webhook URL contains a secret (``sig``): treat it like a password.

The URL lives in a 0600 file, is registered in the vault for redaction, and never appears in logs or error texts.
Teams is optional: without a stored URL ``TeamsSink.send`` does nothing and monitoring (PRTG) stays the safety net.
"""
from __future__ import annotations

import http.client
import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pmworker.alerts import Alert, AlertEvent
from pmworker.files import write_private
from pmworker.vault import CredentialVault

TEAMS_URL_FILE = "teams-webhook.url"

_MAX_URL_LENGTH = 4096
_FIRST_BACKOFF_S = 2  # also the wait before the single retry after a network error
_MAX_MESSAGE_LENGTH = 4000  # keeps the payload far below the 28 KB limit of Teams
_URL_KEY = "teams_webhook_url"
_SIG_KEYS = ("teams_webhook_sig", "teams_webhook_sig_decoded")

_TITLES = {
    AlertEvent.PLAN_STARTED: "Plan gestartet",
    AlertEvent.PLAN_FINISHED: "Plan fertig",
    AlertEvent.VM_FAILED: "VM fehlgeschlagen",
    AlertEvent.SOURCE_RESTARTED: "Alte VM wieder gestartet",
    AlertEvent.PLAN_HALTED: "Plan angehalten",
    AlertEvent.WAITING_FOR_CREDENTIALS: "Worker wartet auf Zugangsdaten",
    AlertEvent.START_MISSED: "Start verpasst",
    AlertEvent.STEP_TIMEOUT: "Schritt über Zeitlimit",
}
_TEST_TITLE = "Testnachricht vom Proxmox-Migrator-Worker"


class TeamsError(Exception):
    """Teams could not be reached or is not configured. The text never contains the webhook URL."""


def validate_webhook_url(url: str) -> None:
    """Raise ValueError (without the URL in the text) unless ``url`` is a usable webhook address."""
    if not url:
        raise ValueError("Die Webhook-Adresse ist leer.")
    if len(url) > _MAX_URL_LENGTH:
        raise ValueError(f"Die Webhook-Adresse ist länger als {_MAX_URL_LENGTH} Zeichen.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Die Webhook-Adresse enthält Leer- oder Steuerzeichen.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise ValueError("Die Webhook-Adresse ist nicht lesbar.") from None
    if parts.scheme != "https":
        raise ValueError("Die Webhook-Adresse muss das Schema https verwenden.")
    if not host:
        raise ValueError("Die Webhook-Adresse enthält keinen Host.")


def _sig_values(url: str) -> list[str]:
    """The value of every ``sig`` query parameter, as written in the URL and URL-decoded."""
    values: list[str] = []
    for part in urlsplit(url).query.split("&"):
        key, sep, raw = part.partition("=")
        if sep and unquote(key) == "sig" and raw:
            values.extend(v for v in (raw, unquote(raw)) if v not in values)
    return values


class TeamsSettings:
    """The webhook URL on disk (0600), mirrored in memory and registered as system secret in the vault."""

    def __init__(self, path: Path, vault: CredentialVault) -> None:
        self._path = path
        self._vault = vault
        self._lock = threading.Lock()  # write_private uses one fixed temp name: no concurrent save/clear/load
        self._url: str | None = None

    def load(self) -> None:
        """Read the stored URL, if any. A damaged file raises ValueError (without its content): fail loud."""
        with self._lock:
            try:
                text = self._path.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                self._forget()
                return
            except UnicodeDecodeError:
                raise ValueError("Die gespeicherte Webhook-Adresse ist nicht lesbar.") from None
            validate_webhook_url(text)
            self._register(text)

    def save(self, url: str) -> None:
        validate_webhook_url(url)
        with self._lock:
            write_private(self._path, url.encode("utf-8"))
            self._register(url)

    def clear(self) -> None:
        with self._lock:
            self._path.unlink(missing_ok=True)
            self._forget()

    def url(self) -> str | None:
        with self._lock:
            return self._url

    def configured(self) -> bool:
        return self.url() is not None

    def _register(self, url: str) -> None:
        self._forget()
        self._vault.put_system(_URL_KEY, url)
        for key, value in zip(_SIG_KEYS, _sig_values(url), strict=False):
            self._vault.put_system(key, value)
        self._url = url

    def _forget(self) -> None:
        for key in (_URL_KEY, *_SIG_KEYS):
            self._vault.remove_system(key)
        self._url = None


def _card(title: str, facts: list[dict[str, str]], message: str) -> dict:
    body: list[dict] = [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}]
    if facts:
        body.append({"type": "FactSet", "facts": facts})
    if message:
        body.append({"type": "TextBlock", "text": message, "wrap": True})
    return {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard",
                "version": "1.2",
                "body": body,
            },
        }],
    }


def build_card(alert: Alert) -> dict:
    facts = [{"title": "Kunde", "value": alert.customer_id}, {"title": "Plan", "value": alert.plan_id}]
    if alert.vm_key:
        facts.append({"title": "VM", "value": alert.vm_key})
    if alert.step:
        facts.append({"title": "Schritt", "value": str(alert.step)})
    message = alert.message
    if len(message) > _MAX_MESSAGE_LENGTH:
        message = message[: _MAX_MESSAGE_LENGTH - 1] + "…"
    return _card(_TITLES.get(alert.event, str(alert.event)), facts, message)


def build_test_card() -> dict:
    return _card(_TEST_TITLE, [], "")


def post_json(url: str, body: bytes, timeout_s: float) -> int:
    """POST ``body`` as JSON and return the HTTP status (also for 4xx/5xx). TeamsError if Teams is unreachable."""
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310 - https is validated on save
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        # Only the type name: str(exc) of urllib errors can embed the URL.
        raise TeamsError(f"Teams nicht erreichbar ({type(exc).__name__}).") from None


class TeamsSink:
    """AlertSink that posts cards from its own daemon thread. ``send`` never blocks and never raises."""

    def __init__(
        self,
        settings: TeamsSettings,
        log: logging.Logger,
        post: Callable[[str, bytes, float], int] = post_json,
        timeout_s: float = 10.0,
        queue_size: int = 200,
        min_interval_s: float = 1.0,
        max_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        self._log = log
        self._post = post
        self._timeout_s = timeout_s
        self._min_interval_s = min_interval_s
        self._max_attempts = max_attempts
        self._sleep = sleep  # retry backoff only; pacing waits on the stop event so stop() stays prompt
        self._queue: queue.Queue[Alert] = queue.Queue(maxsize=queue_size)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._count_lock = threading.Lock()
        self._failures = 0
        self._last_sent: float | None = None

    @property
    def failures(self) -> int:
        """Dropped plus undelivered messages since the start."""
        with self._count_lock:
            return self._failures

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="teams-sink", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        """Ask the thread to end and wait up to ``timeout_s``; returns even if a post hangs (daemon thread)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)

    def send(self, alert: Alert) -> None:
        if not self._settings.configured():
            return
        try:
            self._queue.put_nowait(alert)
        except queue.Full:
            self._fail()
            self._log.warning("Teams-Warteschlange voll: Meldung verworfen.")

    def send_test(self) -> int:
        """One synchronous attempt with the test card; returns the HTTP status. Does not count as failure."""
        url = self._settings.url()
        if url is None:
            raise TeamsError("Teams ist nicht konfiguriert.")
        return self._post(url, self._encode(build_test_card()), self._timeout_s)

    def _fail(self) -> None:
        with self._count_lock:
            self._failures += 1

    @staticmethod
    def _encode(card: dict) -> bytes:
        return json.dumps(card, ensure_ascii=False).encode("utf-8")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                alert = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._pace()
                if self._stop.is_set():
                    return
                self._deliver(alert)
            except Exception as exc:  # noqa: BLE001 - the sender thread must survive anything
                self._fail()
                self._log_undelivered(type(exc).__name__)
            self._last_sent = time.monotonic()

    def _pace(self) -> None:
        if self._last_sent is None:
            return
        remaining = self._last_sent + self._min_interval_s - time.monotonic()
        if remaining > 0:
            self._stop.wait(remaining)

    def _deliver(self, alert: Alert) -> None:
        url = self._settings.url()
        if url is None:  # cleared while the message was queued
            return
        body = self._encode(build_card(alert))
        attempt = 1
        network_retried = False
        while True:
            try:
                status = self._post(url, body, self._timeout_s)
            except TeamsError as exc:  # its text is URL-free by contract; no HTTP status: network or timeout
                if not network_retried:  # one retry for a short outage, separate from the status retries below
                    network_retried = True
                    self._sleep(_FIRST_BACKOFF_S)
                    if self._stop.is_set():
                        return
                    continue
                self._fail()
                self._log_undelivered(str(exc))
                return
            except Exception as exc:  # noqa: BLE001 - only the type name: the text could embed the URL
                self._fail()
                self._log_undelivered(type(exc).__name__)
                return
            if 200 <= status < 300:
                return
            retryable = status == 429 or status >= 500
            if not retryable or attempt == self._max_attempts:
                self._fail()
                self._log_undelivered(f"HTTP {status}")
                return
            self._sleep(2**attempt)
            if self._stop.is_set():
                return
            attempt += 1

    def _log_undelivered(self, reason: str) -> None:
        self._log.error("Teams-Nachricht nicht zugestellt: %s", reason)
