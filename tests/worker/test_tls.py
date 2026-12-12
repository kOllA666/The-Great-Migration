import os
import re
import shutil
import ssl

import pytest

from pmworker.tls import TlsError, ensure_tls, fingerprint_of, server_context

FP = re.compile(r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")


def test_first_call_creates_pair_and_fingerprint(tmp_path):
    m = ensure_tls(tmp_path / "tls")
    assert m.cert_path.exists() and m.key_path.exists()
    assert FP.match(m.fingerprint)
    der = ssl.PEM_cert_to_DER_cert(m.cert_path.read_text())
    assert m.fingerprint == fingerprint_of(der)


def test_key_is_written_private(tmp_path, monkeypatch):
    calls = []
    real_open = os.open

    def spy(path, flags, mode=0o777, *args, **kwargs):
        calls.append((str(path), flags, mode))
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    ensure_tls(tmp_path / "tls")
    key_calls = [(p, mode) for p, _, mode in calls if "worker.key" in p]
    assert key_calls, "Schlüsseldatei wurde nicht über os.open angelegt"
    assert any(mode == 0o600 for _, mode in key_calls)


def test_second_call_keeps_pair_and_fingerprint(tmp_path):
    first = ensure_tls(tmp_path / "tls")
    cert_bytes, key_bytes = first.cert_path.read_bytes(), first.key_path.read_bytes()
    second = ensure_tls(tmp_path / "tls")
    assert second.fingerprint == first.fingerprint
    assert second.cert_path.read_bytes() == cert_bytes
    assert second.key_path.read_bytes() == key_bytes


def test_only_cert_present_refuses_without_writing(tmp_path):
    first = ensure_tls(tmp_path / "a")
    only_cert = tmp_path / "b"
    only_cert.mkdir()
    shutil.copy(first.cert_path, only_cert / "worker.crt")
    with pytest.raises(TlsError) as exc:
        ensure_tls(only_cert)
    assert "löschen" in str(exc.value)
    assert not (only_cert / "worker.key").exists()


def test_key_of_other_pair_refuses(tmp_path):
    a = ensure_tls(tmp_path / "a")
    b = ensure_tls(tmp_path / "b")
    shutil.copy(b.key_path, a.key_path)
    with pytest.raises(TlsError) as exc:
        ensure_tls(tmp_path / "a")
    assert "löschen" in str(exc.value)


def test_server_context_loads_and_requires_tls12(tmp_path):
    ctx = server_context(ensure_tls(tmp_path / "tls"))
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
