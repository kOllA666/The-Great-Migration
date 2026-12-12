import logging

import pytest

from pmworker.vault import CredentialVault, RedactingFilter, Secret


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


@pytest.fixture
def filtered_log(request):
    """Uniquely named logger with a RedactingFilter; the filter is removed afterwards."""
    vault = CredentialVault()
    vault.put("p1", "a", "S3cr3t-4711", entered_by="x")
    log = logging.getLogger(f"test_vault.{request.node.name}")
    flt = RedactingFilter(vault)
    log.addFilter(flt)
    try:
        yield log
    finally:
        log.removeFilter(flt)


def test_redacting_filter_scrubs_formatted_log_message(filtered_log, caplog):
    filtered_log.warning("login mit %s fehlgeschlagen", "S3cr3t-4711")
    assert "S3cr3t" not in caplog.text and "***" in caplog.text


def test_redacting_filter_scrubs_exception_traceback(filtered_log, caplog):
    try:
        raise ConnectionError("auth failed for token S3cr3t-4711")
    except ConnectionError:
        filtered_log.exception("verbindung fehlgeschlagen")
    assert "S3cr3t" not in caplog.text
    assert "ConnectionError: auth failed for token ***" in caplog.text


def test_redacting_filter_scrubs_stack_info(filtered_log, caplog):
    # stack_info renders the source line of the call, which contains the secret
    filtered_log.warning("stack", stack_info=True)  # S3cr3t-4711
    assert "S3cr3t" not in caplog.records[0].stack_info
    assert "S3cr3t" not in caplog.text and "***" in caplog.text


# --- M1: the filter never raises -------------------------------------------------------------------------


def test_redacting_filter_never_raises_on_bad_format_arguments(filtered_log, caplog):
    filtered_log.warning("zwei %s und %s", "S3cr3t-4711")  # one argument missing
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.args == () and "unterdrückt" in record.getMessage()
    assert "S3cr3t" not in caplog.text


def test_redacting_filter_never_raises_if_redaction_fails(caplog):
    class BrokenVault(CredentialVault):
        def redact(self, text):
            raise RuntimeError("Tresor kaputt")

    log = logging.getLogger("test_vault.broken_redact")
    flt = RedactingFilter(BrokenVault())
    log.addFilter(flt)
    try:
        try:
            raise ConnectionError("token S3cr3t-4711")
        except ConnectionError:
            log.exception("geheim S3cr3t-4711")
    finally:
        log.removeFilter(flt)
    record = caplog.records[0]
    assert record.exc_info is None and record.exc_text is None and record.stack_info is None
    assert "S3cr3t" not in caplog.text and "unterdrückt" in record.getMessage()


def test_vault_redacts_system_secret_and_clear_keeps_it():
    v = CredentialVault(); v.put("p1", "a", "plan-wert-1", entered_by="x"); v.put_system("teams_webhook_sig", "sys-wert-2")
    assert v.redact("a=plan-wert-1 b=sys-wert-2") == "a=*** b=***"
    v.clear("p1")
    assert v.redact("a=plan-wert-1 b=sys-wert-2") == "a=plan-wert-1 b=***"
    v.remove_system("teams_webhook_sig")
    assert v.redact("b=sys-wert-2") == "b=sys-wert-2"
    v.remove_system("teams_webhook_sig")  # removing an unknown key is not an error
