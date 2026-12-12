"""Admin identities, one-time enrollment codes and the monitoring token, in their own SQLite file.

Every admin has an individual token. Only its SHA-256 is stored, never the token itself. The same holds for
enrollment codes (hash of the normalized form without dashes) and the monitoring token. Tokens and codes are
never logged and never part of an exception message. All timestamps come from the injected clock.

Failed enrollment attempts are kept in memory only (a restart resets them) and count globally, not per source,
because all clients arrive through the same VPN NAT.
"""

import hashlib
import hmac
import secrets
import sqlite3
import threading
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pmworker.clock import Clock

SCHEMA_VERSION = 1

CONSOLE = "Konsole"
CONSOLE_CODE_TTL = timedelta(minutes=15)
INVITE_TTL_DEFAULT = timedelta(minutes=60)
INVITE_TTL_MAX = timedelta(hours=24)
MAX_FAILURES = 5
FAILURE_WINDOW = LOCKOUT = timedelta(minutes=10)

_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32
_CODE_LENGTH = 12
_NAME_MAX = 64
_CODE_REFUSED = "Freischaltcode ungültig, abgelaufen oder schon benutzt."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS admins (
    admin_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    revoked_at TEXT NULL
);
CREATE TABLE IF NOT EXISTS codes (
    code_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    creator_id TEXT NULL,
    used_at TEXT NULL,
    used_by TEXT NULL
);
CREATE TABLE IF NOT EXISTS monitoring (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    token_hash TEXT NOT NULL
);
"""

# A code is only good while its creator is still an active admin (console codes have no creator).
# revoke() burns open codes, but an invite request that authenticated just before the revoke can
# still insert one afterwards; this check catches that ordering too.
_CREATOR_ACTIVE = (
    " AND (creator_id IS NULL"
    " OR creator_id IN (SELECT admin_id FROM admins WHERE revoked_at IS NULL))"
)


@dataclass(frozen=True)
class AdminIdentity:
    admin_id: str
    name: str


@dataclass(frozen=True)
class AdminInfo:
    admin_id: str
    name: str
    created_at: datetime
    created_by: str
    revoked_at: datetime | None


class EnrollmentError(Exception):
    """The code or the name was refused."""


class EnrollmentLocked(Exception):
    """Too many wrong codes: enrollment is blocked for a while."""


def _to_iso(at: datetime) -> str:
    # Fixed width (always with microseconds) so that SQL string comparison matches time order.
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Zeitstempel müssen zeitzonenbehaftet (aware) sein.")
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def _from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


def _from_iso_or_none(text: str | None) -> datetime | None:
    return None if text is None else _from_iso(text)


def _sha256(text: str) -> str:
    # surrogatepass: arbitrary client input (lone surrogates) must hash to "no match", not raise.
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _normalize_code(code: str) -> str:
    folded = "".join(code.split()).replace("-", "").upper()
    return folded.replace("O", "0").replace("I", "1").replace("L", "1")


def _clean_name(name: str) -> str:
    cleaned = name.strip()
    if not 1 <= len(cleaned) <= _NAME_MAX or any(
        unicodedata.category(ch).startswith("C") for ch in cleaned
    ):
        raise EnrollmentError(f"Name ungültig: 1 bis {_NAME_MAX} Zeichen, keine Steuerzeichen.")
    if cleaned.casefold() == CONSOLE.casefold():  # CONSOLE labels console-created admins in the audit trail
        raise EnrollmentError("Dieser Name ist reserviert.")
    return cleaned


class AdminRegistry:
    def __init__(self, path: Path, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: list[datetime] = []
        self._locked_until: datetime | None = None
        self._conn = sqlite3.connect(path, check_same_thread=False)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            with self._conn:
                self._conn.executescript(_SCHEMA)
                row = self._conn.execute("SELECT version FROM schema_version").fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
                    )
                elif row[0] != SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Unbekannte Schema-Version {row[0]} in {path} "
                        f"(erwartet: {SCHEMA_VERSION})."
                    )
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- enrollment ----------------------------------------------------------

    def create_code(
        self, created_by: str, ttl: timedelta, creator_id: str | None = None
    ) -> tuple[str, datetime]:
        """Create a one-time code (``XXXX-XXXX-XXXX``) and return it with its expiry.

        ``created_by`` is the label recorded on the admin who redeems it; ``creator_id`` is the inviting admin's id
        (None for console codes): revoking that admin burns the codes they left unused.
        """
        if ttl <= timedelta(0) or ttl > INVITE_TTL_MAX:
            raise ValueError(
                f"Gültigkeit des Freischaltcodes muss größer als 0 und höchstens {INVITE_TTL_MAX} sein."
            )
        raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
        now = self._clock.now()
        expires_at = now + ttl
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO codes (code_hash, created_at, expires_at, created_by, creator_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (_sha256(raw), _to_iso(now), _to_iso(expires_at), created_by, creator_id),
            )
        return f"{raw[:4]}-{raw[4:8]}-{raw[8:]}", expires_at

    def redeem(self, code: str, name: str) -> tuple[AdminIdentity, str]:
        """Consume a code and create an admin; return the identity and its token (shown only once)."""
        with self._lock:
            now = self._clock.now()
            self._check_not_locked(now)
            clean = _clean_name(name)
            code_hash = _sha256(_normalize_code(code))
            now_iso = _to_iso(now)
            admin_id = secrets.token_hex(8)
            token = "pmw_" + secrets.token_urlsafe(32)
            with self._conn:
                valid = self._conn.execute(
                    "SELECT 1 FROM codes WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?"
                    + _CREATOR_ACTIVE,
                    (code_hash, now_iso),
                ).fetchone()
                if valid is None:
                    self._refuse_code(now)
                taken = self._conn.execute(
                    "SELECT 1 FROM admins WHERE name_key = ?", (clean.casefold(),)
                ).fetchone()
                if taken is not None:
                    raise EnrollmentError("Name bereits vergeben.")
                consumed = self._conn.execute(
                    "UPDATE codes SET used_at = ?, used_by = ? "
                    "WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?" + _CREATOR_ACTIVE,
                    (now_iso, admin_id, code_hash, now_iso),
                ).rowcount
                if consumed == 0:
                    self._refuse_code(now)
                created_by = self._conn.execute(
                    "SELECT created_by FROM codes WHERE code_hash = ?", (code_hash,)
                ).fetchone()[0]
                self._conn.execute(
                    "INSERT INTO admins (admin_id, name, name_key, token_hash, created_at, created_by) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (admin_id, clean, clean.casefold(), _sha256(token), now_iso, created_by),
                )
        return AdminIdentity(admin_id, clean), token

    def _check_not_locked(self, now: datetime) -> None:
        if self._locked_until is not None and now < self._locked_until:
            raise EnrollmentLocked(
                "Zu viele fehlgeschlagene Versuche. Bitte in einigen Minuten erneut versuchen."
            )

    def _refuse_code(self, now: datetime) -> None:
        self._failures = [f for f in self._failures if now - f < FAILURE_WINDOW]
        self._failures.append(now)
        if len(self._failures) >= MAX_FAILURES:
            # The lock runs LOCKOUT from the failure that completed the set, however spread out they were.
            self._locked_until = now + LOCKOUT
            self._failures.clear()
        raise EnrollmentError(_CODE_REFUSED)

    # -- identities ----------------------------------------------------------

    def authenticate(self, token: str) -> AdminIdentity | None:
        if not isinstance(token, str) or not token.startswith("pmw_"):
            return None
        digest = _sha256(token)
        with self._lock:
            row = self._conn.execute(
                "SELECT admin_id, name FROM admins WHERE token_hash = ? AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
        return None if row is None else AdminIdentity(row[0], row[1])

    def list_admins(self) -> list[AdminInfo]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT admin_id, name, created_at, created_by, revoked_at FROM admins "
                "ORDER BY created_at, rowid"
            ).fetchall()
        return [
            AdminInfo(r[0], r[1], _from_iso(r[2]), r[3], _from_iso_or_none(r[4])) for r in rows
        ]

    def revoke(self, admin_id: str) -> None:
        """Revoke an admin's token immediately; the name stays taken. Repeating it keeps the first time.

        Invitations this admin left unused are burned in the same transaction (marked used, nobody redeemed them).
        """
        with self._lock, self._conn:
            found = self._conn.execute(
                "SELECT 1 FROM admins WHERE admin_id = ?", (admin_id,)
            ).fetchone()
            if found is None:
                raise KeyError(f"Unbekannter Admin: {admin_id}")
            self._conn.execute(
                "UPDATE admins SET revoked_at = ? WHERE admin_id = ? AND revoked_at IS NULL",
                (_to_iso(self._clock.now()), admin_id),
            )
            self._conn.execute(
                "UPDATE codes SET used_at = ? WHERE creator_id = ? AND used_at IS NULL",
                (_to_iso(self._clock.now()), admin_id),
            )

    def has_admins(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM admins WHERE revoked_at IS NULL LIMIT 1"
            ).fetchone()
        return row is not None

    # -- monitoring ----------------------------------------------------------

    def set_monitoring_token(self) -> str:
        """Create a new monitoring token (``pmm_…``); a previous one stops working."""
        token = "pmm_" + secrets.token_urlsafe(32)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO monitoring (id, token_hash) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET token_hash = excluded.token_hash",
                (_sha256(token),),
            )
        return token

    def check_monitoring_token(self, token: str) -> bool:
        if not isinstance(token, str) or not token.startswith("pmm_"):
            return False
        digest = _sha256(token)
        with self._lock:
            row = self._conn.execute("SELECT token_hash FROM monitoring WHERE id = 1").fetchone()
        return row is not None and hmac.compare_digest(row[0], digest)
