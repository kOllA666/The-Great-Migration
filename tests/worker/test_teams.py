import http.server
import json
import logging
import os
import socket
import threading
import time

import pytest

from pmcore.states import StepName
from pmworker.alerts import Alert, AlertEvent
from pmworker.teams import (
    TEAMS_URL_FILE,
    TeamsError,
    TeamsSettings,
    TeamsSink,
    build_card,
    build_test_card,
    post_json,
    validate_webhook_url,
)
from pmworker.vault import CredentialVault

SIG = "S1g-Geheim_0815"
URL = f"https://prod-12.westeurope.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?api-version=2016-06-01&sig={SIG}"
WAIT_S = 5.0


def wait_for(predicate, timeout_s=WAIT_S):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def vault():
    return CredentialVault()


@pytest.fixture
def settings(tmp_path, vault):
    s = TeamsSettings(tmp_path / TEAMS_URL_FILE, vault)
    s.save(URL)
    return s


@pytest.fixture
def make_sink(settings):
    """Builds sinks with fast defaults; every started sink is stopped afterwards."""
    sinks = []

    def make(post, **kwargs):
        kwargs.setdefault("min_interval_s", 0.0)
        kwargs.setdefault("timeout_s", 1.0)
        sink = TeamsSink(settings, logging.getLogger("test_teams"), post=post, **kwargs)
        sinks.append(sink)
        return sink

    yield make
    for sink in sinks:
        sink.stop(timeout_s=0.5)


def vm_failed_alert():
    return Alert(AlertEvent.VM_FAILED, "kunde-1", "plan-1", "w1-vm1", StepName.TRANSFER, "Transfer abgebrochen")


# --- Karte -----------------------------------------------------------------------------------


def test_card_matches_workflows_schema_for_vm_failed():
    assert build_card(vm_failed_alert()) == {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard",
                "version": "1.2",
                "body": [
                    {"type": "TextBlock", "text": "VM fehlgeschlagen", "weight": "Bolder", "size": "Medium", "wrap": True},
                    {"type": "FactSet", "facts": [
                        {"title": "Kunde", "value": "kunde-1"},
                        {"title": "Plan", "value": "plan-1"},
                        {"title": "VM", "value": "w1-vm1"},
                        {"title": "Schritt", "value": "TRANSFER"},
                    ]},
                    {"type": "TextBlock", "text": "Transfer abgebrochen", "wrap": True},
                ],
            },
        }],
    }


def test_card_omits_vm_and_step_when_absent():
    card = build_card(Alert(AlertEvent.PLAN_STARTED, "kunde-1", "plan-1"))
    facts = card["attachments"][0]["content"]["body"][1]["facts"]
    assert [f["title"] for f in facts] == ["Kunde", "Plan"]


def test_card_titles_per_event():
    expected = {
        AlertEvent.PLAN_STARTED: "Plan gestartet",
        AlertEvent.PLAN_FINISHED: "Plan fertig",
        AlertEvent.VM_FAILED: "VM fehlgeschlagen",
        AlertEvent.SOURCE_RESTARTED: "Alte VM wieder gestartet",
        AlertEvent.PLAN_HALTED: "Plan angehalten",
        AlertEvent.WAITING_FOR_CREDENTIALS: "Worker wartet auf Zugangsdaten",
        AlertEvent.START_MISSED: "Start verpasst",
        AlertEvent.STEP_TIMEOUT: "Schritt über Zeitlimit",
    }
    assert set(expected) == set(AlertEvent)  # a new event must get a title
    for event, title in expected.items():
        card = build_card(Alert(event, "k", "p"))
        assert card["attachments"][0]["content"]["body"][0]["text"] == title


def test_card_truncates_long_message_to_4000_chars_with_ellipsis():
    card = build_card(Alert(AlertEvent.VM_FAILED, "k", "p", message="x" * 10_000))
    text = card["attachments"][0]["content"]["body"][2]["text"]
    assert len(text) == 4000 and text.endswith("…") and text[:-1] == "x" * 3999
    short = build_card(Alert(AlertEvent.VM_FAILED, "k", "p", message="y" * 4000))
    assert short["attachments"][0]["content"]["body"][2]["text"] == "y" * 4000


def test_test_card_has_title_and_no_facts():
    body = build_test_card()["attachments"][0]["content"]["body"]
    assert body[0]["text"] == "Testnachricht vom Proxmox-Migrator-Worker"
    assert all(block["type"] != "FactSet" for block in body)


# --- Adresse ---------------------------------------------------------------------------------


def test_url_stored_private_and_registered_as_secret(tmp_path, monkeypatch, vault):
    modes = []
    real_open = os.open

    def spy(path, flags, mode=0o777, **kw):
        modes.append(mode)
        return real_open(path, flags, mode, **kw)

    monkeypatch.setattr(os, "open", spy)
    path = tmp_path / TEAMS_URL_FILE
    s = TeamsSettings(path, vault)
    assert not s.configured() and s.url() is None
    s.save(URL)
    assert modes == [0o600]
    assert path.read_text(encoding="utf-8").strip() == URL
    assert s.configured() and s.url() == URL
    assert vault.redact(URL) == "***"
    assert SIG not in vault.redact(f"Fehler bei …&sig={SIG}&x=1")
    # a fresh instance picks the stored address up and registers it again
    vault2 = CredentialVault()
    s2 = TeamsSettings(path, vault2)
    s2.load()
    assert s2.url() == URL and vault2.redact(URL) == "***" and SIG not in vault2.redact(f"sig={SIG}")


def test_load_without_file_is_not_configured(tmp_path, vault):
    s = TeamsSettings(tmp_path / TEAMS_URL_FILE, vault)
    s.load()
    assert not s.configured()


def test_encoded_sig_is_redacted_in_both_forms(tmp_path, vault):
    s = TeamsSettings(tmp_path / TEAMS_URL_FILE, vault)
    s.save("https://x.example/invoke?sig=ab%2Fcd%2Bef")
    assert vault.redact("a ab%2Fcd%2Bef b ab/cd+ef c") == "a *** b *** c"


def test_clear_removes_file_and_forgets_secrets(tmp_path, vault):
    path = tmp_path / TEAMS_URL_FILE
    s = TeamsSettings(path, vault)
    s.save(URL)
    s.clear()
    assert not path.exists() and not s.configured() and s.url() is None
    assert vault.redact(URL) == URL
    s.clear()  # clearing twice is fine


def test_replacing_url_drops_old_secrets(tmp_path, vault):
    s = TeamsSettings(tmp_path / TEAMS_URL_FILE, vault)
    s.save(URL)
    s.save("https://other.example/invoke?sig=neu-geheim-1")
    assert vault.redact(URL) == URL and vault.redact("sig=neu-geheim-1") == "sig=***"


@pytest.mark.parametrize("bad", [
    "http://secret-host.example/x?sig=GEHEIM123",
    "https://secret host.example/x?sig=GEHEIM123",
    "https://x y/GEHEIM123",
    "ftp://secret-host.example/GEHEIM123",
    "https:///GEHEIM123",
    "https://secret-host.example/GEHEIM123\n",
    "https://secret-host.example/\x00GEHEIM123",
    "https://secret-host.example/" + "G" * 4100,
    "",
])
def test_invalid_url_message_does_not_contain_url(bad):
    with pytest.raises(ValueError) as exc:
        validate_webhook_url(bad)
    text = str(exc.value)
    assert "GEHEIM123" not in text and "secret" not in text and "G" * 20 not in text


def test_valid_url_passes_and_limit_is_4096():
    validate_webhook_url(URL)
    validate_webhook_url("https://x.example/" + "a" * (4096 - len("https://x.example/")))
    with pytest.raises(ValueError):
        validate_webhook_url("https://x.example/" + "a" * (4097 - len("https://x.example/")))


def test_save_invalid_url_keeps_old_one(settings):
    with pytest.raises(ValueError):
        settings.save("http://nope.example")
    assert settings.url() == URL


def test_load_damaged_file_fails_loud_without_url(tmp_path, vault):
    path = tmp_path / TEAMS_URL_FILE
    path.write_text("http://unsicher.example/?sig=GEHEIM123", encoding="utf-8")
    s = TeamsSettings(path, vault)
    with pytest.raises(ValueError) as exc:
        s.load()
    assert "GEHEIM123" not in str(exc.value)


# --- Versand ---------------------------------------------------------------------------------


def test_send_never_blocks_when_post_hangs(make_sink):
    release = threading.Event()

    def hanging_post(url, body, timeout_s):
        release.wait(5)
        return 202

    sink = make_sink(hanging_post, queue_size=10)
    sink.start()
    try:
        began = time.monotonic()
        for _ in range(300):
            sink.send(vm_failed_alert())
        assert time.monotonic() - began < 1.0  # doubled for a loaded CI
        # at most one message is in flight, ten are queued, all others are dropped
        assert 289 <= sink.failures <= 290
        began = time.monotonic()
        sink.stop(timeout_s=0.3)
        assert time.monotonic() - began < 4.0
    finally:
        release.set()


def test_retries_on_429_then_succeeds(make_sink):
    statuses = iter([429, 429, 202])
    done = threading.Event()
    sleeps = []

    def post(url, body, timeout_s):
        status = next(statuses)
        if status == 202:
            done.set()
        return status

    sink = make_sink(post, sleep=sleeps.append)
    sink.start()
    sink.send(vm_failed_alert())
    assert done.wait(WAIT_S)
    sink.stop()
    assert sleeps == [2, 4] and sink.failures == 0


def test_gives_up_after_max_attempts_and_counts_failure(make_sink, caplog):
    calls = []
    sleeps = []

    def post(url, body, timeout_s):
        calls.append(url)
        return 503

    sink = make_sink(post, sleep=sleeps.append, max_attempts=3)
    sink.start()
    sink.send(vm_failed_alert())
    assert wait_for(lambda: sink.failures == 1)
    sink.stop()
    assert len(calls) == 3 and sleeps == [2, 4] and sink.failures == 1
    assert "Teams-Nachricht nicht zugestellt: HTTP 503" in caplog.text


def test_other_status_is_not_retried(make_sink, caplog):
    calls = []
    sleeps = []

    def post(url, body, timeout_s):
        calls.append(1)
        return 400

    sink = make_sink(post, sleep=sleeps.append)
    sink.start()
    sink.send(vm_failed_alert())
    assert wait_for(lambda: sink.failures == 1)
    sink.stop()
    assert len(calls) == 1 and sleeps == [] and "HTTP 400" in caplog.text


def test_network_error_is_retried_once_after_the_first_backoff(make_sink):
    results = iter([TeamsError("Teams nicht erreichbar (TimeoutError)."), 202])
    calls = []
    sleeps = []
    done = threading.Event()

    def post(url, body, timeout_s):
        calls.append(1)
        result = next(results)
        if isinstance(result, Exception):
            raise result
        done.set()
        return result

    sink = make_sink(post, sleep=sleeps.append)
    sink.start()
    sink.send(vm_failed_alert())
    assert done.wait(WAIT_S)
    sink.stop()
    assert len(calls) == 2 and sleeps == [2] and sink.failures == 0


def test_network_error_twice_is_one_failure_after_a_single_retry(make_sink, caplog):
    calls = []
    sleeps = []

    def post(url, body, timeout_s):
        calls.append(1)
        raise TeamsError("Teams nicht erreichbar (URLError).")

    sink = make_sink(post, sleep=sleeps.append)
    sink.start()
    sink.send(vm_failed_alert())
    assert wait_for(lambda: sink.failures == 1)
    sink.stop()
    assert len(calls) == 2 and sleeps == [2] and sink.failures == 1
    assert "Teams-Nachricht nicht zugestellt: Teams nicht erreichbar (URLError)." in caplog.text
    assert "https://" not in caplog.text and SIG not in caplog.text


def test_network_error_retry_is_separate_from_the_status_retries(make_sink):
    results = iter([429, TeamsError("Teams nicht erreichbar (OSError)."), 503, 202])
    calls = []
    sleeps = []
    done = threading.Event()

    def post(url, body, timeout_s):
        calls.append(1)
        result = next(results)
        if isinstance(result, Exception):
            raise result
        if result == 202:
            done.set()
        return result

    sink = make_sink(post, sleep=sleeps.append, max_attempts=3)
    sink.start()
    sink.send(vm_failed_alert())
    assert done.wait(WAIT_S)
    sink.stop()
    assert len(calls) == 4 and sleeps == [2, 2, 4] and sink.failures == 0  # 429 backoff, network retry, 503 backoff


def test_unexpected_exception_is_not_retried(make_sink):
    calls = []
    sleeps = []

    def post(url, body, timeout_s):
        calls.append(1)
        raise RuntimeError("kaputt")

    sink = make_sink(post, sleep=sleeps.append)
    sink.start()
    sink.send(vm_failed_alert())
    assert wait_for(lambda: sink.failures == 1)
    sink.stop()
    assert len(calls) == 1 and sleeps == []


def test_unreachable_teams_logged_without_url(make_sink, caplog):
    def post(url, body, timeout_s):
        raise TeamsError("Teams nicht erreichbar (URLError).")

    sink = make_sink(post, sleep=lambda seconds: None)  # the single network retry must not really wait
    sink.start()
    sink.send(vm_failed_alert())
    assert wait_for(lambda: sink.failures == 1)
    sink.stop()
    assert "nicht zugestellt" in caplog.text and "URLError" in caplog.text
    assert "https://" not in caplog.text and SIG not in caplog.text and "logic.azure.com" not in caplog.text


def test_unexpected_post_exception_logs_only_type_name(make_sink, caplog):
    def post(url, body, timeout_s):
        raise RuntimeError(f"kaputt bei {url}")

    sink = make_sink(post)
    sink.start()
    sink.send(vm_failed_alert())
    assert wait_for(lambda: sink.failures == 1)
    sink.stop()
    assert "RuntimeError" in caplog.text and "https://" not in caplog.text and SIG not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


def test_not_configured_sends_nothing(tmp_path, vault):
    calls = []
    unconfigured = TeamsSettings(tmp_path / TEAMS_URL_FILE, vault)
    sink = TeamsSink(unconfigured, logging.getLogger("test_teams"), post=lambda u, b, t: calls.append(u) or 202,
                     min_interval_s=0.0)
    sink.start()
    try:
        sink.send(vm_failed_alert())
        time.sleep(0.2)
    finally:
        sink.stop(timeout_s=0.5)
    assert calls == [] and sink.failures == 0


def test_delivers_card_json_to_configured_url(make_sink):
    seen = []
    done = threading.Event()

    def post(url, body, timeout_s):
        seen.append((url, json.loads(body.decode("utf-8")), timeout_s))
        done.set()
        return 202

    sink = make_sink(post, timeout_s=7.0)
    sink.start()
    sink.send(vm_failed_alert())
    assert done.wait(WAIT_S)
    sink.stop()
    assert seen == [(URL, build_card(vm_failed_alert()), 7.0)]


def test_pacing_waits_min_interval_between_messages(make_sink):
    stamps = []
    done = threading.Event()

    def post(url, body, timeout_s):
        stamps.append(time.monotonic())
        if len(stamps) == 3:
            done.set()
        return 202

    sink = make_sink(post, min_interval_s=0.15)
    sink.start()
    for _ in range(3):
        sink.send(vm_failed_alert())
    assert done.wait(WAIT_S)
    sink.stop()
    # Windows timers are coarse (~15 ms): allow some slack below the 0.15 s interval
    assert stamps[1] - stamps[0] >= 0.10 and stamps[2] - stamps[1] >= 0.10


def test_send_test_returns_status_and_is_synchronous(make_sink):
    seen = []

    def post(url, body, timeout_s):
        seen.append((url, json.loads(body.decode("utf-8"))))
        return 202

    sink = make_sink(post)  # not started: send_test needs no thread
    assert sink.send_test() == 202
    assert seen == [(URL, build_test_card())] and sink.failures == 0


def test_send_test_propagates_teams_error_without_counting(make_sink):
    def post(url, body, timeout_s):
        raise TeamsError("Teams nicht erreichbar (URLError).")

    sink = make_sink(post)
    with pytest.raises(TeamsError):
        sink.send_test()
    assert sink.failures == 0


def test_send_test_when_not_configured_raises(tmp_path, vault):
    sink = TeamsSink(TeamsSettings(tmp_path / TEAMS_URL_FILE, vault), logging.getLogger("test_teams"),
                     post=lambda u, b, t: 202)
    with pytest.raises(TeamsError):
        sink.send_test()


# --- post_json gegen lokalen HTTP-Server ----------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    status = 202
    received: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        type(self).received.append((self.headers.get("Content-Type"), self.rfile.read(length)))
        self.send_response(type(self).status)
        self.end_headers()

    def log_message(self, *args):  # keep the test output quiet
        pass


@pytest.fixture
def local_server():
    handler = type("H", (_Handler,), {"received": []})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    thread.start()
    yield server, handler
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_post_json_returns_status_including_http_errors(local_server):
    server, handler = local_server
    url = f"http://127.0.0.1:{server.server_address[1]}/hook?sig=x"
    assert post_json(url, b'{"a": 1}', 2.0) == 202
    assert handler.received == [("application/json", b'{"a": 1}')]
    handler.status = 429
    assert post_json(url, b"{}", 2.0) == 429
    handler.status = 500
    assert post_json(url, b"{}", 2.0) == 500


def test_post_json_unreachable_raises_teams_error_without_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again on leaving the block: nothing listens there
    with pytest.raises(TeamsError) as exc:
        post_json(f"http://127.0.0.1:{port}/hook?sig=GEHEIM123", b"{}", 2.0)
    text = str(exc.value)
    assert text.startswith("Teams nicht erreichbar (") and "GEHEIM123" not in text and "127.0.0.1" not in text
