"""Self-signed TLS key pair for the worker; the admin app pins its SHA-256 fingerprint."""
from __future__ import annotations

import datetime
import ssl
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pmworker.files import write_private

CERT_NAME = "worker.crt"
KEY_NAME = "worker.key"
_VALID_DAYS = 3650


class TlsError(Exception):
    """TLS material is incomplete or inconsistent; needs an admin decision."""


@dataclass(frozen=True)
class TlsMaterial:
    cert_path: Path
    key_path: Path
    fingerprint: str


def fingerprint_of(cert_der: bytes) -> str:
    """SHA-256 of the DER certificate as upper-case hex pairs separated by colons."""
    digest = hashes.Hash(hashes.SHA256())
    digest.update(cert_der)
    raw = digest.finalize().hex().upper()
    return ":".join(raw[i:i + 2] for i in range(0, len(raw), 2))


def ensure_tls(directory: Path, common_name: str = "pmworker") -> TlsMaterial:
    cert_path = directory / CERT_NAME
    key_path = directory / KEY_NAME
    have_cert, have_key = cert_path.exists(), key_path.exists()
    if not have_cert and not have_key:
        _create_pair(cert_path, key_path, common_name)
    elif not (have_cert and have_key):
        raise _partial_error(directory)
    cert = _load_matching_pair(cert_path, key_path, directory)
    fingerprint = fingerprint_of(cert.public_bytes(serialization.Encoding.DER))
    return TlsMaterial(cert_path, key_path, fingerprint)


def server_context(material: TlsMaterial) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(material.cert_path), str(material.key_path))
    return ctx


def _partial_error(directory: Path) -> TlsError:
    return TlsError(
        f"TLS-Schlüssel und Zertifikat in {directory} fehlen teilweise oder passen nicht "
        "zusammen. Beide Dateien löschen, um ein neues Paar zu erzeugen – der "
        "Fingerabdruck ändert sich dann und jede Steuer-App muss ihn neu bestätigen."
    )


def _create_pair(cert_path: Path, key_path: Path, common_name: str) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=_VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(common_name)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    write_private(key_path, key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))


def _load_matching_pair(cert_path: Path, key_path: Path, directory: Path) -> x509.Certificate:
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise _partial_error(directory) from exc
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    der = serialization.Encoding.DER
    if cert.public_key().public_bytes(der, spki) != key.public_key().public_bytes(der, spki):
        raise _partial_error(directory)
    return cert
