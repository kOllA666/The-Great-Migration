"""The customer profile on disk: one JSON file, replaced atomically. Not secret (credentials never go in it)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from pmcore.models import CustomerProfile, profile_from_dict, profile_to_dict
from pmworker.files import write_private


PROFILE_DAMAGED = "Kundenprofil beschädigt – bitte neu speichern."


class ProfileDamaged(Exception):
    """The stored profile is not valid JSON or has the wrong shape. The text never contains file content."""


class ProfileStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()  # write_private uses one fixed temp name: no concurrent save/load

    def load(self) -> CustomerProfile | None:
        """The stored profile, or None if there is none. A damaged file raises ProfileDamaged (fail loud)."""
        with self._lock:
            try:
                text = self._path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return None
            except UnicodeDecodeError:
                raise ProfileDamaged(PROFILE_DAMAGED) from None
        try:
            return profile_from_dict(json.loads(text))
        except (ValueError, KeyError, TypeError):  # bad JSON, unknown enum value, missing field, wrong shape
            raise ProfileDamaged(PROFILE_DAMAGED) from None

    def save(self, profile: CustomerProfile) -> None:
        """Replace the profile atomically (temp file next to it, fsync, os.replace)."""
        data = json.dumps(profile_to_dict(profile), ensure_ascii=False, indent=2)
        with self._lock:
            write_private(self._path, data.encode("utf-8"))

    def lookup(self, customer_id: str) -> CustomerProfile:
        """The profile of ``customer_id``; KeyError if there is none or it belongs to another customer."""
        profile = self.load()
        if profile is None or profile.customer_id != customer_id:
            raise KeyError(f"Kein Kundenprofil für {customer_id}.")
        return profile
